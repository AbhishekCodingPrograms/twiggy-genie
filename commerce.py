"""Dataset boundary and transactional commerce operations shared by HTTP and MCP."""
import hashlib
import json
import math
import os
import secrets
import sqlite3
import time
import zipfile
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

DB = os.getenv("TWIGGY_DB", "twiggy.db")
STEP = max(1, int(os.getenv("TWIGGY_STEP_SECONDS", "30")))
STAGES = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]
USER = ContextVar("user")
CENTERS = dict(Bengaluru=(12.972, 77.595), Mumbai=(19.076, 72.878),
               Pune=(18.52, 73.857), Chennai=(13.083, 80.271),
               Delhi=(28.614, 77.209), Hyderabad=(17.385, 78.487))
Diet = Literal["veg", "jain", "eggetarian", "nonveg"]
Allergen = Literal["egg", "dairy", "peanut", "tree_nut", "shellfish", "soy", "gluten"]


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    city: str
    diet: Diet
    allergens: list[Allergen] = []
    budget: StrictInt = Field(default=500, gt=0)
    address: str = Field(default="City centre", min_length=1, max_length=250)
    lat: float | None = Field(default=None, ge=-90, le=90)
    lng: float | None = Field(default=None, ge=-180, le=180)

    @model_validator(mode="after")
    def valid_location(self):
        if self.city not in CENTERS or (self.lat is None) != (self.lng is None):
            raise ValueError("Choose a supported city and supply both coordinates or neither")
        return self


class Restaurant(BaseModel):
    id: str = Field(pattern=r"^R[0-9]{3}$")
    name: str
    city: str
    cuisine: str
    rating: float
    lat: float
    lng: float
    is_open: bool
    price_band: int
    open_hours: str


class Dish(BaseModel):
    id: str = Field(pattern=r"^D[0-9]{4}$")
    restaurant_id: str
    name: str
    veg_type: Literal["veg", "egg", "nonveg"]
    jain_friendly: bool
    spice_level: int = Field(ge=0, le=5)
    allergens: list[Allergen]
    price: StrictInt = Field(gt=0)
    prep_minutes: StrictInt = Field(gt=0)
    rating: float


class Item(Dish):
    eta_minutes: int
    quantity: int = 1
    eligible: bool


class Match(Restaurant):
    dishes: list[Item]


class Results(BaseModel):
    restaurants: list[Match]


class Cart(BaseModel):
    items: list[Item]
    total: int
    eta_minutes: int
    restaurant: str | None
    address: str


class Preview(Cart):
    confirmation_id: str
    expires_at: float
    requires_second_confirmation: bool


class Order(Cart):
    order_id: str
    status: str
    created_at: float


def dataset(name):
    with zipfile.ZipFile(next(Path(__file__).parent.glob("*twiggy_genie*.zip"))) as z:
        with z.open(f"twiggy_genie_v1/{name}.json") as f:
            return json.loads(f.read(2_000_000))


# Explicit schemas drop descriptions before lookup, ranking or serialization.
REST = {r.id: r for r in map(Restaurant.model_validate, dataset("restaurants"))}
DISH = {d.id: d for d in map(Dish.model_validate, dataset("dishes"))}
MENUS = {rid: [] for rid in REST}
for dish in DISH.values():
    MENUS[dish.restaurant_id].append(dish)


@contextmanager
def transaction():
    db = sqlite3.connect(DB, timeout=10)
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            yield db
    finally:
        db.close()


def init():
    with transaction() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS users(
          id INTEGER PRIMARY KEY, email TEXT UNIQUE, password BLOB, profile TEXT NOT NULL,
          cart TEXT DEFAULT '{}', preview TEXT, pending TEXT);
        CREATE TABLE IF NOT EXISTS sessions(
          digest TEXT PRIMARY KEY, uid INTEGER REFERENCES users, expires REAL);
        CREATE TABLE IF NOT EXISTS orders(
          id TEXT PRIMARY KEY, uid INTEGER REFERENCES users, snapshot TEXT, created REAL, cancelled INTEGER DEFAULT 0);
        """)


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def authenticate(token):
    with transaction() as db:
        row = db.execute("SELECT uid FROM sessions WHERE digest=? AND expires>?",
                         (digest(token), time.time())).fetchone()
        return row and row[0]


def state(db):
    profile, cart = db.execute("SELECT profile, cart FROM users WHERE id=?", (USER.get(),)).fetchone()
    return Profile.model_validate_json(profile), json.loads(cart)


def allowed(d, diet, allergens):
    if diet == "jain" and not d.jain_friendly:
        return False
    types = {"veg": ["veg"], "jain": ["veg"], "eggetarian": ["veg", "egg"],
             "nonveg": ["veg", "egg", "nonveg"]}
    return d.veg_type in types[diet] and not set(allergens).intersection(d.allergens)


def travel(r, p):
    lat, lng = CENTERS[p.city] if p.lat is None else (p.lat, p.lng)
    a, b, delta = map(math.radians, (lat, r.lat, lng - r.lng))
    h = math.sin((a-b)/2)**2 + math.cos(a)*math.cos(b)*math.sin(delta/2)**2
    return math.ceil(2 * 6371 * math.asin(math.sqrt(min(h, 1))) * 60 / 30)


def item(d, p, qty=1):
    r = REST[d.restaurant_id]
    return Item(**d.model_dump(), quantity=qty, eta_minutes=d.prep_minutes + travel(r, p),
                eligible=r.is_open and r.city == p.city and allowed(d, p.diet, p.allergens)
                and d.price * qty <= p.budget)


def get_menu(restaurant_id: str) -> Match:
    """Full menu including unavailable dishes. Check eligible before adding."""
    if restaurant_id not in REST:
        raise ValueError("Unknown restaurant")
    with transaction() as db:
        p, _ = state(db)
    return Match(**REST[restaurant_id].model_dump(),
                 dishes=[item(d, p) for d in MENUS[restaurant_id]])


def search_restaurants(query: str = "", cuisine: str = "", veg: bool = False,
                       min_rating: float = 0, max_price: int | None = None,
                       max_eta_minutes: int | None = None, min_spice: int = 0,
                       max_spice: int = 5, diet: Diet | None = None,
                       exclude: list[Allergen] | None = None, quantity: int = 1,
                       restaurant_id: str = "") -> Results:
    """Open local matches. Rating is restaurant rating, price covers quantity, ETA in minutes."""
    with transaction() as db:
        p, _ = state(db)
    matches = []
    if not 1 <= quantity <= 99:
        raise ValueError("Quantity must be 1–99")
    for r in REST.values():
        if (r.city != p.city or not r.is_open or r.rating < min_rating
                or cuisine.lower() not in r.cuisine.lower() or restaurant_id and r.id != restaurant_id):
            continue
        dishes = []
        for d in MENUS[r.id]:
            if query.lower() not in (r.name + " " + d.name).lower():
                continue
            if not min_spice <= d.spice_level <= max_spice or veg and d.veg_type != "veg":
                continue
            if not allowed(d, diet or p.diet, exclude or []):
                continue
            i = item(d, p, quantity)
            if (i.eligible and (max_price is None or d.price*quantity <= max_price)
                    and (max_eta_minutes is None or i.eta_minutes <= max_eta_minutes)):
                dishes.append(i)
        if dishes:
            matches.append(Match(**r.model_dump(), dishes=dishes))
    return Results(restaurants=sorted(matches, key=lambda r: -r.rating))


def quote(p, cart):
    items = [item(DISH[k], p, n) for k, n in cart.items()]
    if len({i.restaurant_id for i in items}) > 1:
        raise ValueError("Choose one restaurant per cart")
    total = sum(i.price*i.quantity for i in items)
    if total > p.budget:
        raise ValueError(f"Total ₹{total} exceeds your ₹{p.budget} budget")
    if any(not i.eligible for i in items):
        raise ValueError("Blocked by diet, allergy, city or restaurant availability")
    return Cart(items=items, total=total, eta_minutes=max((i.eta_minutes for i in items), default=0),
                restaurant=REST[items[0].restaurant_id].name if items else None,
                address=f"{p.address}, {p.city}")


def view_cart() -> Cart:
    """See your cart and delivered total in rupees."""
    with transaction() as db:
        return quote(*state(db))


def add_to_cart(dish_id: str, quantity: StrictInt = 1,
                mode: Literal["add", "set", "replace", "remove"] = "add",
                replace_id: str | None = None) -> Cart:
    """Add quantity, set absolute quantity, remove a line or replace replace_id atomically."""
    with transaction() as db:
        p, cart = state(db)
        if dish_id not in DISH or not 1 <= quantity <= 99:
            raise ValueError("Invalid dish or quantity")
        if mode in ("replace", "remove"):
            key = dish_id if mode == "remove" else replace_id
            if key not in cart:
                raise ValueError("Line missing")
            del cart[key]
        if mode != "remove":
            cart[dish_id] = quantity + (0 if mode == "set" else cart.get(dish_id, 0))
            if cart[dish_id] > 99:
                raise ValueError("Too many items")
        result = quote(p, cart)
        db.execute("UPDATE users SET cart=?, preview=NULL, pending=NULL WHERE id=?",
                   (json.dumps(cart), USER.get()))
        return result


def preview_order() -> Preview:
    """Show this preview, then ask for explicit approval. Above ₹2000 ask twice."""
    with transaction() as db:
        cart = quote(*state(db))
        if not cart.items:
            raise ValueError("Empty cart")
        result = Preview(**cart.model_dump(), confirmation_id=secrets.token_urlsafe(24),
                         expires_at=time.time()+300, requires_second_confirmation=cart.total > 2000)
        db.execute("UPDATE users SET preview=?, pending=NULL WHERE id=?",
                   (result.model_dump_json(), USER.get()))
        return result


def place_order(confirmation_id: str, second_confirmation: bool = False) -> Order:
    """Only after approval. For >₹2000 first call arms a second request. Ask again before retrying with second_confirmation=true."""
    uid = USER.get()
    with transaction() as db:
        raw = db.execute("SELECT preview FROM users WHERE id=?", (uid,)).fetchone()[0]
        data = json.loads(raw or "{}")
        cart = quote(*state(db))
        if (data.get("confirmation_id") != confirmation_id or data["expires_at"] <= time.time()
                or any(data[k] != v for k, v in cart.model_dump().items())):
            raise ValueError("Invalid or expired confirmation. Preview again.")
        if cart.total > 2000 and not (data.get("armed") and second_confirmation):
            data["armed"] = True
            db.execute("UPDATE users SET preview=? WHERE id=?", (json.dumps(data), uid))
        else:
            oid, now = secrets.token_hex(12), time.time()
            db.execute("INSERT INTO orders VALUES(?,?,?,?,0)", (oid, uid, cart.model_dump_json(), now))
            db.execute("UPDATE users SET cart='{}', preview=NULL, pending=NULL WHERE id=?", (uid,))
            return Order(**cart.model_dump(), order_id=oid, created_at=now, status="PLACED")
    raise ValueError("Second confirmation required above ₹2000. Ask again.")


def order_state(order_id, cancel):
    with transaction() as db:
        row = db.execute("SELECT snapshot,created,cancelled FROM orders WHERE uid=? AND id=?",
                         (USER.get(), order_id)).fetchone()
        if not row:
            raise ValueError("Order not found")
        snapshot, created, cancelled = row
        status = "CANCELLED" if cancelled else STAGES[min(4, int((time.time()-created)//STEP))]
        if cancel:
            if status not in STAGES[:2]:
                raise ValueError("Cancellation window closed")
            db.execute("UPDATE orders SET cancelled=1 WHERE id=?", (order_id,))
            status = "CANCELLED"
        return Order(**json.loads(snapshot), order_id=order_id, created_at=created, status=status)


def track_order(order_id: str) -> Order:
    """Check a simulated order."""
    return order_state(order_id, False)


def cancel_order(order_id: str) -> Order:
    """Cancel before preparation starts."""
    return order_state(order_id, True)


TOOLS = [search_restaurants, get_menu, view_cart, add_to_cart, preview_order,
         place_order, track_order, cancel_order]
