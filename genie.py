"""Bounded English planner. Only the user's turn is parsed as instructions."""
import json
import re

import commerce as c

FOODS = set("chicken biryani paneer mutton prawn curry egg fried rice dosa idli sambar masala "
            "fish crab thali butter chaat salad noodles manchurian paratha custard brownie "
            "gulab jamun chikki vada pav dal chole bhature dabeli roll khichdi tikka upma "
            "puri rasmalai chilli lemon quinoa sprouts".split())
CUISINES = ("south indian", "north indian", "street food", "chinese", "healthy", "seafood", "dessert")
NUMBERS = dict(one=1, two=2, three=3, four=4, five=5, six=6, ten=10)


def pending(value=None):
    with c.transaction() as db:
        uid = c.USER.get()
        if value is None:
            raw = db.execute("SELECT pending FROM users WHERE id=?", (uid,)).fetchone()[0]
            return json.loads(raw or "{}")
        # Don't revive a preview invalidated by a concurrent edit.
        db.execute("UPDATE users SET pending=? WHERE id=? AND (preview IS NULL OR "
                   "json_extract(preview,'$.confirmation_id')=? OR ? IS NULL)",
                   (json.dumps(value), uid, value.get("id"), value.get("id")))


def answer(kind, text, **other):
    return dict(kind=kind, text=text, **other)


def restrictions(text):
    filters = {}
    money = re.search(r"(under|below|within|up to|max(?:imum)?|budget(?: of)?|less than)\s*₹?\s*(\d+)", text)
    if money:
        filters["max_price"] = int(money[2]) - int(money[1] in {"under", "below", "less than"})
    eta = re.search(r"(\d+)\s*min", text)
    if eta:
        filters["max_eta_minutes"] = int(eta[1])
    if re.search(r"\bjain\b", text):
        filters["diet"] = "jain"
    elif re.search(r"\bveg(?:etarian)?\b", re.sub(r"non[- ]veg", "", text)):
        filters["veg"] = True
    if "mild" in text or "not spicy" in text or "light" in text:
        filters["max_spice"] = 2
    elif "spicy" in text and "less spicy" not in text:
        filters["min_spice"] = 4
    excluded = set()
    # Expand common coordinated lists such as "no peanuts or dairy".
    text = re.sub(r"((?:no |without |allergic to |avoid )[^.;]+)",
                  lambda m: re.sub(r",\s*| (?:and|or) ", " no ", m[0]), text)
    for word, tag in dict(peanut="peanut", dairy="dairy", milk="dairy", soy="soy",
                          gluten="gluten", egg="egg", shellfish="shellfish",
                          almond="tree_nut", **{"tree nut": "tree_nut"}).items():
        if re.search(rf"(?:without|no|avoid|allerg\w* to|exclude)\s+{word}s?\b|{word}s?[- ](?:free|allerg)", text):
            excluded.add(tag)
    if re.search(r"\b(?:no nuts|nut[- ]free)\b", text):
        excluded.update(["peanut", "tree_nut"])
    if excluded:
        filters["exclude"] = sorted(excluded)
    return filters


async def preview(call, filters):
    cart = await call("preview_order")
    pending({"id": cart.pop("confirmation_id"), "filters": filters})
    lines = ", ".join(f"{i['quantity']} × {i['name']} (₹{i['price']} each)" for i in cart["items"])
    extra = " Two approvals required above ₹2,000." if cart["requires_second_confirmation"] else ""
    return answer("preview", f"{lines} from {cart['restaurant']} · ₹{cart['total']} · "
                  f"{cart['eta_minutes']} min to {cart['address']}.{extra} Say yes to order.",
                  cart=cart)


async def respond(message, call):
    text = message.strip().lower().rstrip(".!?").replace("biryanis", "biryani")
    text = re.sub(r"(?<=\d),(?=\d)", "", text).replace("tree_nut", "tree nut")
    text = re.sub(r"\b(?:rs\.?|inr)\s*(?=\d)", "₹", text)
    prior = pending()
    offer = prior.get("offer")
    if offer and text == "yes":
        return answer("clarify", "Would you like to review the alternative? Say ‘show alternative’ to preview it.")
    if text in {"show alternative", "review usual"} and offer:
        # An offer can only create a fresh preview, never authorize checkout.
        await call("add_to_cart", dish_id=offer["id"], quantity=offer["quantity"])
        return await preview(call, prior["filters"])
    if text == "yes":
        if not prior.get("id"):
            return answer("clarify", "What would you like to preview first?")
        try:
            order = await call("place_order", confirmation_id=prior["id"],
                               second_confirmation=prior.get("again", False))
        except ValueError as exc:
            if "Second confirmation required" not in str(exc):
                pending({})
                raise
            pending({**prior, "again": True})
            return answer("again", "This exceeds ₹2,000. Say yes again to confirm the total.")
        return answer("ordered", f"Placed order {order['order_id']} for ₹{order['total']}.", order=order)

    pending({"filters": prior.get("filters", {})})
    if text in {"no", "stop", "never mind"}:
        return answer("stopped", "Nothing ordered. Your cart is still available.")
    if re.fullmatch(r"(track|cancel)(?: (?:my |the )?(?:last )?order)?(?: [a-f0-9]{24})?", text):
        with c.transaction() as db:
            latest = db.execute("SELECT id FROM orders WHERE uid=? ORDER BY created DESC LIMIT 1",
                                (c.USER.get(),)).fetchone()
        explicit = re.search(r"\b[a-f0-9]{24}\b", text)
        if not latest:
            return answer("blocked", "You have no orders.")
        order = await call("track_order" if text.startswith("track") else "cancel_order",
                           order_id=explicit[0] if explicit else latest[0])
        return answer("status", f"{order['order_id']} · {order['status']}", order=order)

    cart = await call("view_cart")
    items = cart["items"]
    filters = prior.get("filters", {})
    if text in {"my usual", "order my usual", "the usual", "reorder"}:
        if items:
            return answer("clarify", "Clear your current cart before choosing your usual?")
        with c.transaction() as db:
            rows = db.execute("""
                SELECT json_extract(line.value,'$.id'), json_extract(line.value,'$.quantity')
                FROM orders, json_each(snapshot,'$.items') AS line
                WHERE uid=? AND cancelled=0
                GROUP BY 1,2 ORDER BY count(*) DESC, max(created) DESC LIMIT 1
            """, (c.USER.get(),)).fetchone()
        if not rows:
            return answer("clarify", "No previous uncancelled orders yet. What would you like?")
        dish_id, quantity = rows
        matches = await call("search_restaurants", quantity=quantity,
                             restaurant_id=c.DISH[dish_id].restaurant_id, **filters)
        for restaurant in matches["restaurants"]:
            for dish in restaurant["dishes"]:
                if dish["id"] == dish_id:
                    pending({"filters": filters, "offer": {"id": dish_id, "quantity": quantity}})
                    return answer("usual", f"Your usual is {quantity} × {dish['name']} from "
                                  f"{restaurant['name']} for ₹{quantity*dish['price']}. "
                                  "Review it before ordering?", alternative=dish)
        return answer("blocked", "Your usual is unavailable within your current limits. Try a different dish.")
    if text in {"preview", "checkout", "show cart", "cart"}:
        return await preview(call, filters)
    if text in {"clear", "clear cart", "empty cart"}:
        for i in items:
            await call("add_to_cart", dish_id=i["id"], mode="remove")
        return answer("cleared", "Cart cleared.")

    swap = "less spicy" in text or text.startswith(("swap", "replace"))
    edit = text.startswith(("make it", "change it", "make that"))
    quantity = re.search(r"(?:^|\border |\bget |\bfor |\bmake it |\bmake that |\bchange it to )"
                         r"(\d+|one|two|three|four|five|six|ten)\b(?!\s*min)", text)
    qty = (NUMBERS.get(quantity[1]) or int(quantity[1])) if quantity else None
    if (edit or swap) and len(items) != 1:
        return answer("clarify", "Which dish should I change?")
    if edit and qty is not None and not swap:
        i = items[0]
        limits = restrictions(text)
        if set(limits) - {"max_price"}:
            return answer("clarify", "Should I swap the dish to match the new preferences?")
        filters.update(limits)
        if i["price"]*qty > filters.get("max_price", float("inf")):
            return answer("blocked", "That quantity exceeds your requested limit.")
        await call("add_to_cart", dish_id=i["id"], mode="set", quantity=qty)
        return await preview(call, filters)

    if not items and not prior.get("clarifying"):
        filters = {}
    new = restrictions(text)
    if "exclude" in new:
        new["exclude"] = sorted(set(new["exclude"] + filters.get("exclude", [])))
    filters.update(new)
    if swap:
        if "less spicy" in text:
            filters.pop("min_spice", None)
            filters["max_spice"] = items[0]["spice_level"] - 1
        text = re.split(r"\b(?:for|with)\b", text)[-1]
    qty = qty if qty is not None else (items[0]["quantity"] if swap else prior.get("qty", 1))
    words = set(re.findall("[a-z]+", text)) & FOODS
    if "egg" in filters.get("exclude", []):
        words.discard("egg")
    cuisine = next((x for x in CUISINES if x in text), "")
    rid = re.search(r"\br\d{3}\b", text)
    named = re.search(r"\bfrom ([a-z ]+? \d+)\b", text)
    if not (words or cuisine or rid or named or swap or
            re.search(r"\b(spicy|mild|light|jain|lunch|dinner|breakfast|recommend|surprise)\b", text)):
        pending({"clarifying": True, "filters": filters, "qty": qty})
        return answer("clarify", "What dish or cuisine would you like?")
    if items and not swap:
        return answer("clarify", "Would you like to swap your dish or clear the cart?")
    results = await call("search_restaurants", cuisine=cuisine, quantity=qty,
                         restaurant_id=rid[0].upper() if rid else "", **filters)
    choices = [d for r in results["restaurants"]
               if not named or named[1] == r["name"].lower()
               for d in r["dishes"] if words <= set(re.findall("[a-z]+", d["name"].lower()))
               and (not swap or d["id"] != items[0]["id"])]
    if not choices:
        followup = {"clarifying": True, "filters": filters, "qty": qty}
        pending(followup)
        reason = f"No eligible local match for {qty} within your limits."
        if swap or named or rid:
            return answer("blocked", reason + " Which other dish or restaurant should I check?")
        # Relax the dish or cuisine only. Offer a smaller portion explicitly
        # when even the cheapest local dish cannot meet the requested count.
        pool = results["restaurants"]
        if cuisine:
            pool = (await call("search_restaurants", quantity=qty, **filters))["restaurants"]
        if not pool and qty > 1:
            pool = (await call("search_restaurants", quantity=1, **filters))["restaurants"]
        options = [d for r in pool for d in r["dishes"]]
        if not options:
            return answer("blocked", reason + " No other local dish fits either. Would you like to stop or specify a different price limit?")
        def rank(d):
            overlap = words.intersection(re.findall("[a-z]+", d["name"].lower()))
            return (-len(overlap), -d["rating"], d["price"])
        candidate = min(options, key=rank)
        count = candidate["quantity"]
        pending({**followup, "offer": {"id": candidate["id"], "quantity": count}})
        return answer("blocked", reason + f" Would you consider {count} × {candidate['name']} "
                      f"({candidate['veg_type']}, ₹{candidate['price'] * count} total, "
                      f"{candidate['eta_minutes']} min) instead? Say ‘show alternative’ to review.",
                      alternative=candidate)
    pick = min(choices, key=lambda d: (-d["rating"], d["eta_minutes"], d["price"]))
    await call("add_to_cart", dish_id=pick["id"], quantity=qty,
               **({"mode": "replace", "replace_id": items[0]["id"]} if swap else {}))
    return await preview(call, filters)
