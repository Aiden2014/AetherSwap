"""Match inventory assets to completed BUFF purchases without guessing by name."""
import math
import time
from decimal import Decimal, InvalidOperation

SOLD_PENDING_PRICE = "sold_pending_price"


def is_holding(purchase: dict) -> bool:
    """A confirmed sale leaves holdings even if its proceeds are still unknown."""
    if purchase.get("listing_status") == SOLD_PENDING_PRICE:
        return False
    price = purchase.get("sale_price")
    try:
        return price is None or float(price) <= 0
    except (TypeError, ValueError):
        return False


def positive_price(value):
    try:
        price = round(float(value), 2)
        return price if math.isfinite(price) and price > 0 else None
    except (ValueError, TypeError, OverflowError):
        return None


def buff_purchase_reference(order):
    """Prefer payment time; delivery can happen much later than the purchase."""
    purchased_at = None
    for field in ("buyer_pay_time", "transact_time"):
        try:
            value = float(order.get(field))
            if value > 1e12:
                value /= 1000
            if math.isfinite(value) and 946684800 <= value <= time.time() + 60:
                purchased_at = value
                break
        except (ValueError, TypeError, OverflowError):
            pass
    return {"purchase_id": str(order["id"]), "purchased_at": purchased_at}


def _fingerprint(item):
    try:
        item = {**(item.get("info") or {}), **item}
        wear = Decimal(str(item.get("paintwear")))
        seed = int(item["paintseed"])
        if not wear.is_finite() or not 0 <= wear <= 1:
            return None
        # A float and seed together identify the individual skin across a trade.
        return float(wear), seed
    except (ValueError, TypeError, KeyError, InvalidOperation, OverflowError):
        return None


def match_buff_purchases(items, orders, steam_id, all_inventory=None):
    matches = {}
    candidates = {}
    for item in items:
        assetid = str(item["assetid"])
        fingerprint = _fingerprint(item)
        unique_skin = fingerprint and sum(
            other.get("market_hash_name") == item.get("market_hash_name")
            and _fingerprint(other) == fingerprint
            for other in (all_inventory if all_inventory is not None else items)
        ) == 1
        exact, by_skin = {}, {}
        for order in orders:
            if not isinstance(order, dict) or order.get("state") != "SUCCESS":
                continue
            if str(order.get("progress")) in {"104", "105", "106"}:
                continue
            buyer = str(order.get("buyer_steamid") or "")
            if buyer and buyer != steam_id:
                continue
            asset = order.get("asset_info") or {}
            bill = str(order.get("id") or "").strip()
            if not isinstance(asset, dict) or not bill or not positive_price(order.get("price")):
                continue
            name = asset.get("market_hash_name") or (order.get("goods_info") or {}).get("market_hash_name")
            if name and name != item.get("market_hash_name"):
                continue
            ids = {str(value) for value in (asset.get("assetid"), asset.get("new_assetid"), order.get("new_assetid")) if value}
            if assetid in ids:
                exact[bill] = order
            elif name and unique_skin and fingerprint == _fingerprint(asset):
                by_skin[bill] = order
        found = exact or by_skin
        if len(found) == 1:
            candidates[assetid] = next(iter(found.values()))
    # One historical purchase cannot supply costs for two inventory assets.
    bills = [str(order["id"]) for order in candidates.values()]
    for assetid, order in candidates.items():
        if bills.count(str(order["id"])) == 1:
            matches[assetid] = order
    return matches


def buff_commodity_prices(items, orders, steam_id):
    """Offer same-product costs when fungible items have no recipient ID mapping.

    A common price is safe to prefill as a product price reference. Different
    costs require the user's selection; neither path claims an exact bill match.
    """
    by_name = {}
    for order in orders:
        if (not isinstance(order, dict) or order.get("state") != "SUCCESS"
                or str(order.get("progress")) in {"104", "105", "106"}
                or not steam_id or str(order.get("buyer_steamid") or "") != steam_id):
            continue
        asset = order.get("asset_info") or {}
        goods = order.get("goods_info") or {}
        if not isinstance(asset, dict) or not isinstance(goods, dict):
            continue
        name = asset.get("market_hash_name") or goods.get("market_hash_name")
        bill = str(order.get("id") or "").strip()
        price = positive_price(order.get("price"))
        if name and bill and price:
            by_name.setdefault(name, {}).setdefault(bill, order)
    result = {}
    for item in items:
        rows = list(by_name.get(item.get("market_hash_name"), {}).values())
        if not rows or item.get("paintwear") is not None:
            continue
        # BUFF's container tag also supports inventory cached before commodity
        # was exposed by the Steam scanner. Never infer this from an item name.
        is_container = all(
            (((row.get("goods_info") or {}).get("tags") or {}).get("type") or {}).get("internal_name", "").lower()
            == "csgo_type_weaponcase" for row in rows
        )
        if not item.get("commodity") and not is_container:
            continue
        counts = {}
        for row in rows:
            price = positive_price(row.get("price"))
            counts[price] = counts.get(price, 0) + 1
        choices = [{"price": price, "count": counts[price]} for price in sorted(counts)]
        result[str(item["assetid"])] = {
            "price": choices[0]["price"] if len(choices) == 1 else None,
            "source": "buff_same_price" if len(choices) == 1 else "buff_choices",
            "price_candidates": choices,
            "purchase_candidates": [
                {**buff_purchase_reference(row), "price": positive_price(row["price"])}
                for row in rows
            ],
            **(buff_purchase_reference(rows[0]) if len(rows) == 1 else {}),
        }
    return result
