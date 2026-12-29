import math
import secrets
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import delete, func, select, update

from .catalogue import (
    DISH_BY_ID, KNOWN_ALLERGENS, RESTAURANT_BY_ID, RESTAURANTS, blocked_allergen,
    diet_allows, matching_menu, normalize_allergens, normalize_text, restaurant_summary, with_eta,
)
from .database import cart_items, carts, confirmations, orders, users
from .store import AppError, now_ms

HIGH_TOTAL = 2000
ORDER_STATES = ("PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED")
DIET_RANK = {"nonveg": 0, "eggetarian": 1, "veg": 2, "jain": 3}


def restrict(previous, requested):
    old_diet, new_diet = previous.get("diet"), requested.get("diet")
    diet = new_diet if DIET_RANK.get(new_diet, -1) > DIET_RANK.get(old_diet, 0) else old_diet
    guards = {}
    if diet is not None:
        guards["diet"] = diet
    guards["exclude_allergens"] = normalize_allergens([
        *previous.get("exclude_allergens", []), *requested.get("exclude_allergens", []),
    ])
    for key in ("max_total", "max_eta_minutes"):
        limit = min(previous.get(key, math.inf), requested.get(key, math.inf))
        if math.isfinite(limit):
            guards[key] = limit
    return guards


def iso_time(milliseconds):
    return (datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=milliseconds)).isoformat(
        timespec="milliseconds"
    ).replace("+00:00", "Z")


def cart_for(profile, revision, guards, rows):
    items = []
    for row in rows:
        dish = with_eta(DISH_BY_ID[row["dish_id"]], profile)
        items.append({**dish, "quantity": row["quantity"], "line_total": dish["price"] * row["quantity"]})
    return {
        "revision": revision,
        "restaurant": restaurant_summary(RESTAURANT_BY_ID[items[0]["restaurant_id"]]) if items else None,
        "items": items, "total": sum(item["line_total"] for item in items), "currency": "INR",
        "eta_minutes": max((item["eta_minutes"] for item in items), default=None),
        "budget_limit": min(profile["budget"], guards.get("max_total", math.inf)),
        "max_eta_minutes": guards.get("max_eta_minutes"),
    }


def assert_cart(profile, guards, cart):
    for item in cart["items"]:
        restaurant = RESTAURANT_BY_ID[item["restaurant_id"]]
        if not restaurant["is_open"]:
            raise AppError("RESTAURANT_CLOSED", f"{restaurant['name']} is closed.", 409)
        if restaurant["city"] != profile["city"]:
            raise AppError("WRONG_CITY", "This restaurant does not deliver to the account city.")
        if restaurant["id"] != cart["restaurant"]["id"]:
            raise AppError("MIXED_RESTAURANTS", "Choose dishes from one restaurant per cart.", 409)
        if not diet_allows(item, profile["diet"]) or not diet_allows(item, guards.get("diet")):
            raise AppError("DIET_RESTRICTION", f"{item['name']} does not fit your diet.", 409)
        allergen = blocked_allergen(item, [*profile["allergens"], *guards.get("exclude_allergens", [])])
        if allergen:
            label = allergen.replace("_", " ")
            message = (f"{item['name']} is flagged for {label}." if allergen in KNOWN_ALLERGENS
                       else f"The catalogue does not verify {label}.")
            raise AppError("ALLERGEN_RESTRICTION", message, 409)
    if cart["total"] > cart["budget_limit"]:
        total, budget = cart["total"], cart["budget_limit"]
        raise AppError("BUDGET_EXCEEDED", f"The cart would cost ₹{total}, above your ₹{budget} limit.", 409,
                       {"total": total, "budget_limit": budget, "high_total": total > HIGH_TOTAL})
    if cart["max_eta_minutes"] is not None and cart["eta_minutes"] is not None and cart["eta_minutes"] > cart["max_eta_minutes"]:
        raise AppError("ETA_EXCEEDED", f"The estimated delivery exceeds your {cart['max_eta_minutes']}-minute limit.", 409)


def assert_revision(args, revision):
    if args.get("expected_revision", revision) != revision:
        raise AppError("CART_CHANGED", "Your cart changed. Review the latest cart before trying again.", 409)


class Commerce:
    def __init__(self, store, *, now=now_ms, confirmation_ttl=180000, phase_ms=12000):
        self.store = store
        self.now = now
        self.confirmation_ttl = confirmation_ttl
        self.phase_ms = phase_ms

    def profile(self, user_id, conn=None):
        return self.store.get_user(user_id, conn)["profile"]

    @staticmethod
    def cart_record(conn, user_id, *, read_only=False):
        # All cart writers take this row lock before reading cart lines or confirmation IDs.
        query = select(carts).where(carts.c.user_id == user_id).with_for_update(read=read_only)
        row = conn.execute(query).mappings().one()
        return row["revision"], row["guards"]

    @staticmethod
    def cart_rows(conn, user_id):
        query = select(cart_items.c.dish_id, cart_items.c.quantity).where(
            cart_items.c.user_id == user_id,
        ).order_by(cart_items.c.position)
        return conn.execute(query).mappings().all()

    @staticmethod
    def remove_confirmations(conn, user_id):
        conn.execute(delete(confirmations).where(confirmations.c.user_id == user_id))

    def search(self, user_id, args):
        profile = self.profile(user_id)
        city = args.get("city", profile["city"])
        destination = profile if city == profile["city"] else {**profile, "city": city, "location": None}
        query = normalize_text(args.get("query"))
        name = normalize_text(args.get("restaurant_name"))
        results = []
        for restaurant in RESTAURANTS:
            if (restaurant["city"] != city or (args["open_only"] and not restaurant["is_open"])
                    or name not in normalize_text(restaurant["name"])):
                continue
            known = query in normalize_text(f"{restaurant['name']} {restaurant['cuisine']}")
            if not known and args.get("dish_query"):
                continue
            matching = matching_menu(restaurant, destination, args if known else {**args, "dish_query": query})
            if matching:
                results.append({
                    **restaurant_summary(restaurant),
                    "eta_minutes": min(dish["eta_minutes"] for dish in matching),
                    "min_price": min(dish["price"] for dish in matching),
                    "matching_dish_count": len(matching), "top_dishes": matching[:3],
                })
        results.sort(key=lambda row: (-row["is_open"], -row["rating"], row["eta_minutes"]))
        return {"count": len(results), "restaurants": results[:args["limit"]]}

    def menu(self, user_id, args):
        restaurant = RESTAURANT_BY_ID.get(args["restaurant_id"].upper())
        if not restaurant:
            raise AppError("RESTAURANT_NOT_FOUND", "Restaurant not found.", 404)
        profile = self.profile(user_id)
        destination = profile if restaurant["city"] == profile["city"] else {
            **profile, "city": restaurant["city"], "location": None,
        }
        return {"restaurant": restaurant_summary(restaurant), "dishes": matching_menu(restaurant, destination, args)}

    def view_cart(self, user_id, _args=None):
        with self.store.transaction() as conn:
            revision, guards = self.cart_record(conn, user_id, read_only=True)
            return cart_for(self.profile(user_id, conn), revision, guards, self.cart_rows(conn, user_id))

    def replace_cart(self, conn, user_id, guards, rows):
        conn.execute(delete(cart_items).where(cart_items.c.user_id == user_id))
        if rows:
            conn.execute(cart_items.insert(), [
                {**row, "user_id": user_id, "position": position} for position, row in enumerate(rows)
            ])
        conn.execute(update(carts).where(carts.c.user_id == user_id).values(revision=carts.c.revision + 1, guards=guards))
        self.remove_confirmations(conn, user_id)

    def change_cart(self, user_id, args):
        with self.store.transaction() as conn:
            revision, previous = self.cart_record(conn, user_id)
            profile = self.profile(user_id, conn)
            assert_revision(args, revision)
            quantities = {row["dish_id"]: row["quantity"] for row in self.cart_rows(conn, user_id)}
            action = args["action"]
            dish_id, old_id = args.get("dish_id", "").upper(), args.get("replace_dish_id", "").upper()
            restaurant_id = args.get("restaurant_id", "").upper()
            quantity = args.get("quantity", 1)
            if "items" in args:
                if action != "add" or dish_id or "quantity" in args or old_id:
                    raise AppError("INVALID_CART_UPDATE", "Choose either a batch of items or one cart edit.")
                for item in args["items"]:
                    item_id = item["dish_id"].upper()
                    self.require_dish(item_id, restaurant_id)
                    new_quantity = quantities.get(item_id, 0) + item["quantity"]
                    self.check_quantity(new_quantity)
                    quantities[item_id] = new_quantity
            elif action == "clear":
                quantities.clear()
            elif action == "remove" or (action == "set" and quantity == 0):
                if dish_id not in quantities:
                    raise AppError("CART_ITEM_NOT_FOUND", "That item is not in your cart.", 404)
                del quantities[dish_id]
            else:
                self.require_dish(dish_id, restaurant_id)
                if action == "swap":
                    if old_id not in quantities:
                        raise AppError("CART_ITEM_NOT_FOUND", "Choose an existing cart item to swap.", 404)
                    del quantities[old_id]
                self.check_quantity(quantity)
                new_quantity = quantity if action == "set" else quantities.get(dish_id, 0) + quantity
                self.check_quantity(new_quantity)
                quantities[dish_id] = new_quantity
            guards = restrict(previous, args) if quantities else {}
            rows = [{"dish_id": dish_id, "quantity": count} for dish_id, count in quantities.items()]
            cart = cart_for(profile, revision + 1, guards, rows)
            assert_cart(profile, guards, cart)
            self.replace_cart(conn, user_id, guards, rows)
            return cart

    @staticmethod
    def require_dish(dish_id, restaurant_id):
        dish = DISH_BY_ID.get(dish_id)
        if not dish or (restaurant_id and dish["restaurant_id"] != restaurant_id):
            raise AppError("DISH_NOT_FOUND", "Dish not found at the selected restaurant.", 404)

    @staticmethod
    def check_quantity(quantity):
        if not 1 <= quantity <= 50:
            raise AppError("INVALID_QUANTITY", "Choose a quantity between 1 and 50.")

    def create_confirmation(self, conn, user_id, revision, stage):
        ticket = secrets.token_urlsafe(24)
        expires = self.now() + self.confirmation_ttl
        conn.execute(confirmations.insert().values(
            id=ticket, user_id=user_id, cart_revision=revision, stage=stage, expires_at=expires,
        ))
        return {"confirmation_id": ticket, "expires_at": iso_time(expires)}

    def preview(self, user_id, args):
        with self.store.transaction() as conn:
            revision, previous = self.cart_record(conn, user_id)
            assert_revision(args, revision)
            rows = self.cart_rows(conn, user_id)
            if not rows:
                raise AppError("EMPTY_CART", "Add something to your cart first.", 409)
            guards = restrict(previous, args)
            profile = self.profile(user_id, conn)
            changed = guards != previous
            cart = cart_for(profile, revision + changed, guards, rows)
            assert_cart(profile, guards, cart)
            if changed:
                self.replace_cart(conn, user_id, guards, rows)
            else:
                self.remove_confirmations(conn, user_id)
            return {**self.create_confirmation(conn, user_id, cart["revision"], 1),
                    "requires_extra_confirmation": cart["total"] > HIGH_TOTAL, "cart": cart}

    def order_status(self, row, time=None):
        time = self.now() if time is None else time
        cancelled = row["cancelled_at"]
        step = max(0, min(len(ORDER_STATES) - 1, (time - row["placed_at"]) // self.phase_ms))
        return {
            "order_id": row["id"], "status": ORDER_STATES[step] if cancelled is None else "CANCELLED",
            "placed_at": iso_time(row["placed_at"]),
            "updated_at": iso_time(cancelled if cancelled is not None else row["placed_at"] + step * self.phase_ms),
            "can_cancel": cancelled is None and step < 2, "cart": row["snapshot"],
        }

    @staticmethod
    def order_query(user_id, restaurant_name="", *, include_cancelled=True):
        query = select(orders).where(orders.c.user_id == user_id)
        if not include_cancelled:
            query = query.where(orders.c.cancelled_at.is_(None))
        if restaurant_name:
            name = orders.c.snapshot["restaurant"]["name"].astext
            normalized = func.btrim(func.regexp_replace(func.lower(name), "[^a-z0-9]+", " ", "g"))
            query = query.where(normalized.contains(restaurant_name, autoescape=True))
        return query.order_by(orders.c.placed_at.desc(), orders.c.sequence.desc())

    def find_order(self, conn, user_id, order_id=None, restaurant_name=None, *, lock=False):
        if order_id:
            query = self.order_query(user_id).where(orders.c.id == order_id)
        elif restaurant_name and not normalize_text(restaurant_name):
            raise AppError("ORDER_NOT_FOUND", "No matching order was found.", 404)
        else:
            query = self.order_query(user_id, normalize_text(restaurant_name), include_cancelled=not restaurant_name)
        if lock:
            query = query.with_for_update()
        row = conn.execute(query.limit(1)).mappings().one_or_none()
        if row is None:
            raise AppError("ORDER_NOT_FOUND", "No matching order was found.", 404)
        return row

    def track(self, user_id, args):
        with self.store.connection() as conn:
            return self.order_status(self.find_order(conn, user_id, args.get("order_id"), args.get("restaurant_name")))

    def place(self, user_id, args):
        with self.store.transaction() as conn:
            revision, guards = self.cart_record(conn, user_id)
            ticket = conn.execute(select(confirmations).where(
                confirmations.c.id == args["confirmation_id"], confirmations.c.user_id == user_id,
            )).mappings().one_or_none()
            if not ticket or ticket["expires_at"] <= self.now() or ticket["cart_revision"] != revision:
                raise AppError("INVALID_CONFIRMATION", "Preview the current cart again to get a fresh confirmation.", 409)
            profile = self.profile(user_id, conn)
            cart = cart_for(profile, revision, guards, self.cart_rows(conn, user_id))
            if not cart["items"]:
                raise AppError("EMPTY_CART", "Add something to your cart first.", 409)
            assert_cart(profile, guards, cart)
            if cart["total"] > HIGH_TOTAL and ticket["stage"] == 1:
                self.remove_confirmations(conn, user_id)
                return {"status": "HIGH_TOTAL_CONFIRMATION_REQUIRED",
                        **self.create_confirmation(conn, user_id, revision, 2), "cart": cart}
            if ticket["stage"] == 2 and not args.get("confirm_high_total"):
                raise AppError("HIGH_TOTAL_CONFIRMATION_REQUIRED",
                               "Confirm the high-total prompt before placing this order.", 409)
            row = {"id": str(uuid4()), "snapshot": cart, "placed_at": self.now(), "cancelled_at": None}
            conn.execute(orders.insert().values(**row, user_id=user_id))
            self.replace_cart(conn, user_id, {}, [])
            return {"status": "PLACED", "order": self.order_status(row)}

    def cancel(self, user_id, args):
        with self.store.transaction() as conn:
            row = self.find_order(conn, user_id, args["order_id"], lock=True)
            if row["cancelled_at"] is not None:
                return self.order_status(row)
            time = self.now()
            if not self.order_status(row, time)["can_cancel"]:
                raise AppError("TOO_LATE_TO_CANCEL", "This order has already started preparing.", 409)
            conn.execute(update(orders).where(orders.c.id == row["id"], orders.c.user_id == user_id).values(
                cancelled_at=time,
            ))
            return self.order_status({**dict(row), "cancelled_at": time})

    def update_profile(self, user_id, profile, confirm_cart_clear=False):
        with self.store.transaction() as conn:
            updated = {**profile, "allergens": normalize_allergens(profile["allergens"])}
            revision, guards = self.cart_record(conn, user_id)
            rows = self.cart_rows(conn, user_id)
            try:
                assert_cart(updated, guards, cart_for(updated, revision, guards, rows))
            except AppError:
                if rows and not confirm_cart_clear:
                    raise AppError("CART_CLEAR_CONFIRMATION_REQUIRED",
                                   "These preferences make your current cart invalid. Saving them will empty your cart.", 409)
                guards, rows = {}, []
            conn.execute(update(users).where(users.c.id == user_id).values(profile=updated))
            self.replace_cart(conn, user_id, guards, rows)
            self.store.reset_genie(conn, user_id)
            return self.store.get_user(user_id, conn)

    def reset_chat(self, user_id):
        with self.store.transaction() as conn:
            self.cart_record(conn, user_id, read_only=True)
            if not self.cart_rows(conn, user_id):
                self.store.reset_genie(conn, user_id)

    def list_orders(self, user_id, args):
        query = self.order_query(user_id, normalize_text(args.get("restaurant_name")),
                                 include_cancelled=args["include_cancelled"])
        with self.store.connection() as conn:
            rows = conn.execute(query.limit(args["limit"])).mappings().all()
            return {"orders": [self.order_status(row) for row in rows]}
