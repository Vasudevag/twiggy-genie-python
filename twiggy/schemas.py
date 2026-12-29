import re
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints, model_validator

CENTERS = {
    "Bengaluru": (12.9716, 77.5946),
    "Mumbai": (19.0760, 72.8777),
    "Delhi": (28.6139, 77.2090),
    "Hyderabad": (17.3850, 78.4867),
    "Chennai": (13.0827, 80.2707),
    "Pune": (18.5204, 73.8567),
}
CITY_NAMES = {name.lower(): name for name in CENTERS} | {
    "bangalore": "Bengaluru", "bombay": "Mumbai", "new delhi": "Delhi",
    "madras": "Chennai", "poona": "Pune",
}


def city_alias(value):
    return CITY_NAMES.get(value.strip().lower(), value.strip()) if isinstance(value, str) else value


def normalize_email(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"(?!\.)(?!.*\.\.)[A-Za-z0-9_'+\-.]*[A-Za-z0-9_+\-]@"
        r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}",
        value,
    ):
        raise ValueError("Invalid email address.")
    return value.lower()


def integer_number(value):
    # JSON has one number type. Match JavaScript's acceptance of integral values like 2.0.
    return int(value) if isinstance(value, float) and value.is_integer() else value


Integer = Annotated[int, BeforeValidator(integer_number)]
City = Annotated[Literal["Bengaluru", "Mumbai", "Delhi", "Hyderabad", "Chennai", "Pune"], BeforeValidator(city_alias)]
Diet = Literal["veg", "jain", "eggetarian", "nonveg"]
VegType = Literal["veg", "egg", "nonveg"]
Allergen = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)]
Allergens = Annotated[list[Allergen], Field(max_length=25)]
Budget = Annotated[Integer, Field(ge=1, le=100000)]
Minutes = Annotated[Integer, Field(ge=1, le=240)]
Spice = Annotated[Integer, Field(ge=0, le=5)]
Rating = Annotated[float, Field(ge=0, le=5)]
Revision = Annotated[Integer, Field(ge=0)]
ShortID = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=30)]
LongID = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Query = Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)]
Address = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=250)]
Email = Annotated[str, StringConstraints(max_length=254), BeforeValidator(normalize_email)]


class Model(BaseModel):
    model_config = ConfigDict(strict=True, allow_inf_nan=False)


class Input(Model):
    @model_validator(mode="before")
    @classmethod
    def reject_null_fields(cls, value):
        if isinstance(value, dict) and any(value[key] is None for key in cls.model_fields.keys() & value.keys()):
            raise ValueError("Omit optional fields with no value.")
        return value


class Point(Input):
    lat: Annotated[float, Field(ge=-90, le=90)]
    lng: Annotated[float, Field(ge=-180, le=180)]


class Profile(Input):
    city: City
    diet: Diet
    allergens: Allergens = Field(default_factory=list)
    budget: Budget = 500
    address: Address | None = None
    location: Point | None = None


class AddressProfile(Profile):
    address: Address


class ProfileUpdate(AddressProfile):
    confirm_cart_clear: bool = False


class Login(Input):
    email: Email
    password: Annotated[str, StringConstraints(min_length=1, max_length=128)]


class Register(Login):
    password: Annotated[str, StringConstraints(min_length=10, max_length=128)]
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    profile: AddressProfile


class Demo(Input):
    city: City = "Bengaluru"


class Chat(Input):
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600)]


class Filters(Input):
    cuisine: Annotated[str, StringConstraints(max_length=100)] | None = None
    dish_query: Query | None = Field(None, description="Dish name or substring such as chicken biryani.")
    diet: Diet | None = Field(None, description="An additional restriction. The account diet always applies.")
    veg: bool | None = Field(None, description="Set true for vegetarian only.")
    veg_type: VegType | None = None
    jain_friendly: bool | None = None
    exclude_allergens: Allergens | None = None
    max_price: Budget | None = Field(None, description="Maximum rupees per dish, inclusive.")
    min_rating: Rating | None = None
    min_dish_rating: Rating | None = None
    max_eta_minutes: Minutes | None = None
    min_spice_level: Spice | None = None
    max_spice_level: Spice | None = None


class Search(Filters):
    city: City | None = None
    query: Query | None = None
    restaurant_name: Query | None = None
    open_only: bool = True
    limit: Annotated[Integer, Field(ge=1, le=30)] = 12


class Menu(Filters):
    restaurant_id: ShortID


class Preview(Input):
    diet: Diet | None = None
    exclude_allergens: Allergens | None = None
    max_total: Budget | None = None
    max_eta_minutes: Minutes | None = None
    expected_revision: Revision | None = Field(None, description="Prevent edits to a stale cart revision.")


class BatchItem(Input):
    dish_id: ShortID
    quantity: Annotated[Integer, Field(ge=1, le=50)] = 1


class Change(Preview):
    action: Literal["add", "set", "remove", "swap", "clear"] = "add"
    dish_id: ShortID | None = None
    replace_dish_id: ShortID | None = None
    items: Annotated[list[BatchItem], Field(min_length=1, max_length=8)] | None = Field(
        None, description="Add multiple dishes atomically. Use only with the add action."
    )
    restaurant_id: ShortID | None = None
    quantity: Annotated[Integer, Field(ge=0, le=50)] | None = None


class Place(Input):
    confirmation_id: LongID
    confirm_high_total: bool | None = Field(None, description="True after the second explicit approval. Use the new ID.")


class Track(Input):
    order_id: LongID | None = None
    restaurant_name: LongID | None = None


class ListOrders(Input):
    restaurant_name: Query | None = None
    include_cancelled: bool = False
    limit: Annotated[Integer, Field(ge=1, le=20)] = 10


class Cancel(Input):
    order_id: LongID


class Empty(Input):
    pass


Number = int | float


class Dish(Model):
    id: str
    restaurant_id: str
    name: str
    veg_type: VegType
    jain_friendly: bool
    spice_level: Number
    allergens: list[str]
    price: Number
    prep_minutes: Number
    rating: Number
    eta_minutes: Number


class Restaurant(Model):
    id: str
    name: str
    city: str
    cuisine: str
    rating: Number
    open_hours: str
    is_open: bool
    price_band: Number


class SearchRestaurant(Restaurant):
    eta_minutes: Number
    min_price: Number
    matching_dish_count: Number
    top_dishes: list[Dish]


class SearchResult(Model):
    count: Number
    restaurants: list[SearchRestaurant]


class MenuResult(Model):
    restaurant: Restaurant
    dishes: list[Dish]


class CartItem(Dish):
    quantity: Number
    line_total: Number


class Cart(Model):
    revision: Number
    restaurant: Restaurant | None
    items: list[CartItem]
    total: Number
    currency: Literal["INR"]
    eta_minutes: Number | None
    budget_limit: Number
    max_eta_minutes: Number | None


class PreviewResult(Model):
    confirmation_id: str
    expires_at: str
    requires_extra_confirmation: bool
    cart: Cart


class Order(Model):
    order_id: str
    status: Literal["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED", "CANCELLED"]
    placed_at: str
    updated_at: str
    can_cancel: bool
    cart: Cart


class Orders(Model):
    orders: list[Order]


class PlaceResult(Model):
    status: Literal["PLACED", "HIGH_TOTAL_CONFIRMATION_REQUIRED"]
    order: Order | None = None
    confirmation_id: str | None = None
    expires_at: str | None = None
    cart: Cart | None = None


class IntentPlan(Model):
    dish: Annotated[str, Field(max_length=75)] | None
    cuisine: Literal["South Indian", "North Indian", "Street Food", "Chinese", "Biryani", "Seafood", "Healthy", "Desserts"] | None
    restaurant: Annotated[str, Field(max_length=75)] | None
    diet: Diet | None
    excluded_allergens: Annotated[list[Annotated[str, Field(max_length=30)]], Field(max_length=10)]
    max_total: Budget | None
    max_eta_minutes: Minutes | None
    quantity: Annotated[Integer, Field(ge=1, le=50)] | None
    spice: Literal["spicy", "mild", "any"]
    mode: Literal["prepare", "suggest", "clarify"]
