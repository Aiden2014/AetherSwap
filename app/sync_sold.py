import time
from typing import Any, Dict, List, Tuple

from app.inventory_holdings import SOLD_PENDING_PRICE, is_holding, positive_price


def apply_history_sale(purchase: dict, sale_price, sold_at: float) -> dict:
    """Mutate a confirmed assetid match and return only fields needing a write."""
    price = positive_price(sale_price)
    if price is None and positive_price(purchase.get("sale_price")) is not None:
        return {}
    fields = {
        "sale_price": price,
        "listing": False,
        "listing_status": SOLD_PENDING_PRICE if price is None else None,
    }
    if purchase.get("sold_at") is None:
        fields["sold_at"] = sold_at
    if purchase.get("pending_receipt"):
        fields["pending_receipt"] = False
    changes = {key: value for key, value in fields.items() if purchase.get(key) != value}
    purchase.update(changes)
    return changes


def _fill_assetid_from_inventory(purchases: List[dict], inv_items: List[dict], sold_assetids: set) -> int:
    used_assetids = {str(p.get("assetid")).strip() for p in purchases if p.get("assetid")}
    used_assetids.update(sold_assetids)
    filled = 0
    for p in purchases:
        if p.get("assetid") or not is_holding(p):
            continue
        pname = (p.get("name") or "").strip()
        if not pname:
            continue
        for it in inv_items:
            aid = str(it.get("assetid") or "").strip()
            if not aid or aid in used_assetids:
                continue
            mhn = (it.get("market_hash_name") or "").strip()
            iname = (it.get("name") or "").strip()
            if mhn == pname or iname == pname:
                p["assetid"] = aid
                p["listing"] = False
                p["listing_status"] = None
                p["pending_receipt"] = False
                used_assetids.add(aid)
                filled += 1
                break
    return filled


def run_sync_sold_from_history(log_fn=None) -> Tuple[bool, Dict[str, Any]]:
    from app.config_loader import get_steam_credentials
    from app.state import get_state
    from app.steam_listings import _cookies_to_dict, fetch_my_history_sold

    cred = get_steam_credentials()
    cookies = cred.get("cookies") or ""
    if not cookies:
        return False, {"error": "未配置 Steam Cookie"}
    c = _cookies_to_dict(cookies)
    if not c.get("steamLoginSecure"):
        return False, {"error": "Cookie 中无 steamLoginSecure，请重新登录 Steam"}
    if log_fn:
        log_fn("正在拉取 Steam 市场历史 Sold 记录…", "info")
    sold_assetids = set()
    ok, sold_map, err_msg = fetch_my_history_sold(c, sold_assetids_out=sold_assetids)
    if not ok:
        return False, {"error": err_msg or "拉取市场历史失败"}
    sold_assetids.update(sold_map)
    if log_fn:
        log_fn(f"确认售出 {len(sold_assetids)} 条，可回读价格 {len(sold_map)} 条", "info")

    inventory = []
    try:
        from app.inventory_cs2 import scan_cs2_inventory
        if log_fn:
            log_fn("正在拉取 CS2 库存…", "info")
        ok, inv_items, err = scan_cs2_inventory()
        if ok and inv_items:
            inventory = inv_items
        elif not ok and log_fn:
            log_fn(f"拉取库存失败: {err}", "warn")
    except Exception as e:
        if log_fn:
            log_fn(f"拉取库存异常: {e}", "warn")

    _state = get_state()
    purchases = _state.get_purchases()
    updated = 0
    sold_at = time.time()
    for p in purchases:
        aid = str(p.get("assetid") or "").strip()
        if not aid or aid not in sold_assetids or positive_price(p.get("sale_price")) is not None:
            continue
        if apply_history_sale(p, sold_map.get(aid), sold_at):
            updated += 1
    filled = _fill_assetid_from_inventory(purchases, inventory, sold_assetids)
    if log_fn and filled:
        log_fn(f"库存匹配填充 assetid {filled} 条", "info")
    if updated or filled:
        _state.replace_transactions(purchases, _state.get_sales())
    return True, {"updated": updated, "filled": filled, "sold_count": len(sold_assetids)}
