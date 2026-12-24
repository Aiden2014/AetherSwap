import json
import time
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import urlencode
from config import get_steam
from steam.session import create_market_session, get_market, post_market
from utils.delay import jittered_sleep
try:
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
except Exception:
    pass
# Steam retired /market/mylistings/ and /market/removelisting/ with the 2026-11
# market rebuild. Listings are read through the QueryMyListings query action and
# removed through the CancelSellListing mutation action on /market/actions.
MARKET_ACTIONS_URL = "https://steamcommunity.com/market/actions"
LISTING_CATEGORIES = ("active", "pendingconfirmation")
LISTING_PAGE_SIZE = 50
LISTING_MAX_PAGES = 200
TIMEOUT = 25
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/116.0.0.0 Safari/537.36"
)
_QUERY_HEADERS = {
    "User-Agent": _USER_AGENT,
    "Accept": "application/json, text/plain, */*",
    "X-Requested-With": "XMLHttpRequest",
    "x-valve-request-type": "queryAction",
    "Referer": "https://steamcommunity.com/market/",
}
_MUTATION_HEADERS = {
    "User-Agent": _USER_AGENT,
    "Accept": "application/json, text/plain, */*",
    "Content-Type": "application/json; charset=utf-8",
    "x-valve-request-type": "mutationAction",
    "Origin": "https://steamcommunity.com",
    "Referer": "https://steamcommunity.com/market/",
}
def _cookies_to_dict(cookies) -> dict:
    if isinstance(cookies, dict):
        return dict(cookies)
    out = {}
    for part in (cookies or "").split(";"):
        s = part.strip()
        if "=" in s:
            k, _, v = s.partition("=")
            out[k.strip()] = v.strip()
    return out
def _query_my_listings(cookies: dict, category: str, start: int):
    """Return (data, error) for one QueryMyListings page."""
    qp = json.dumps(
        [start, LISTING_PAGE_SIZE, {"bGetAllData": True, "category": category}],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    url = f"{MARKET_ACTIONS_URL}?{urlencode({'q': 'QueryMyListings', 'qp': qp})}"
    try:
        r = get_market(url, headers=_QUERY_HEADERS, cookies=cookies, timeout=TIMEOUT, verify=False)
    except Exception as exc:
        return None, f"读取 Steam 在售列表异常: {type(exc).__name__}"
    if r.status_code == 401:
        return None, "Steam 返回未登录，Cookie 可能已失效，请重新登录"
    if r.status_code != 200:
        return None, f"读取 Steam 在售列表失败 HTTP {r.status_code}"
    try:
        payload = r.json()
    except Exception:
        return None, "Steam 在售接口返回非 JSON"
    if not isinstance(payload, dict):
        return None, "Steam 在售接口返回格式异常"
    data = payload.get("data")
    if not isinstance(data, dict):
        data = payload
    e_result = data.get("eResult")
    if e_result is not None:
        try:
            if int(e_result) != 1:
                return None, f"Steam 在售接口返回 eResult={e_result}"
        except (TypeError, ValueError):
            return None, f"Steam 在售接口返回 eResult={e_result}"
    return data, ""
def _listing_asset(info: dict) -> dict:
    listing = info.get("listing")
    for candidate in (listing.get("asset") if isinstance(listing, dict) else None, info.get("asset")):
        if isinstance(candidate, dict):
            return candidate
    return {}
def _listing_id(info: dict) -> str:
    listing = info.get("listing")
    for source in (listing, info):
        if not isinstance(source, dict):
            continue
        for key in ("listingid", "listing_id"):
            value = str(source.get(key) or "").strip()
            if value:
                return value
    return ""
def _fetch_listing_index(cookies: dict) -> Tuple[Optional[Dict[str, Dict[str, Any]]], str]:
    """Map assetid -> listing identity for every cancellable sell listing."""
    index: Dict[str, Dict[str, Any]] = {}
    for category in LISTING_CATEGORIES:
        start = 0
        total = None
        for _ in range(LISTING_MAX_PAGES):
            data, err = _query_my_listings(cookies, category, start)
            if data is None:
                return None, err
            if total is None:
                raw_total = data.get("cTotal", data.get("cTotalListings"))
                try:
                    total = int(raw_total)
                except (TypeError, ValueError):
                    total = 0
            items = data.get("rgItems")
            if items is None:
                items = data.get("rgListings")
            rows = list(items.values()) if isinstance(items, dict) else (items or [])
            page_rows = 0
            for info in rows:
                if not isinstance(info, dict):
                    continue
                page_rows += 1
                asset = _listing_asset(info)
                assetid = str(asset.get("id") or asset.get("assetid") or "").strip()
                listing_id = _listing_id(info)
                if not assetid or not listing_id:
                    continue
                description = info.get("description")
                classid = str(
                    asset.get("classid")
                    or (description.get("classid") if isinstance(description, dict) else "")
                    or ""
                ).strip()
                instanceid = str(
                    asset.get("instanceid")
                    or (description.get("instanceid") if isinstance(description, dict) else "")
                    or "0"
                ).strip()
                index[assetid] = {
                    "listingid": listing_id,
                    "classid": classid,
                    "instanceid": instanceid or "0",
                    "appid": str(asset.get("appid") or "730"),
                    "contextid": str(asset.get("contextid") or "2"),
                    "category": category,
                }
            if page_rows == 0 or data.get("bMore") is False:
                break
            start += LISTING_PAGE_SIZE
            if total and start >= total:
                break
    return index, ""
def _get_assetids_by_class_instance(
    session, steam_id: str, appid: str, contextid: str, classid: str, instanceid: str
) -> Optional[set]:
    result = set()
    url = f"https://steamcommunity.com/inventory/{steam_id}/{appid}/{contextid}"
    last_assetid = None
    try:
        while True:
            params = {"l": "english", "count": 2000, "_": int(time.time() * 1000)}
            if last_assetid:
                params["start_assetid"] = last_assetid
            r = session.get(url, params=params, verify=False, timeout=20)
            if r.status_code != 200:
                return None
            try:
                data = r.json() if r.text else {}
            except (ValueError, TypeError):
                return None
            if data.get("success") != 1:
                return None
            assets = data.get("assets") or []
            for asset in assets:
                cid = str(asset.get("classid", ""))
                iid = str(asset.get("instanceid") or "0")
                if cid == classid and iid == instanceid:
                    aid = str(asset.get("assetid", ""))
                    if aid:
                        result.add(aid)
            if not data.get("more_items"):
                break
            last_assetid = data.get("last_assetid")
            if not last_assetid and assets:
                last_assetid = assets[-1].get("assetid")
            if not last_assetid:
                break
            jittered_sleep(0.5)
    except Exception:
        return None
    return result
def _cancel_sell_listing(cookies: dict, listing_id: str) -> Tuple[bool, str]:
    """Submit the CancelSellListing mutation. Never retried: it is a write."""
    try:
        resp = post_market(
            MARKET_ACTIONS_URL,
            json_body={"m": "CancelSellListing", "mp": [str(listing_id)]},
            headers=_MUTATION_HEADERS,
            cookies=cookies,
            timeout=TIMEOUT,
            verify=False,
        )
    except Exception as exc:
        return False, f"下架请求异常: {type(exc).__name__}，结果未知，请刷新市场状态后再操作"
    if resp.status_code == 401:
        return False, "Steam 返回未登录，Cookie 可能已失效，请重新登录"
    if resp.status_code == 429:
        return False, "Steam 限流（HTTP 429），下架未提交，请稍后重试"
    if resp.status_code != 200:
        return False, f"下架请求失败 HTTP {resp.status_code}"
    try:
        payload = resp.json()
    except Exception:
        return False, "下架响应无法解析，结果未知，请刷新市场状态后再操作"
    result = payload.get("data") if isinstance(payload, dict) else None
    if result == 1:
        return True, ""
    return False, f"Steam 拒绝了下架请求 (code={result})"
def delist_item(assetid: str, name: str, log_fn: Optional[Callable[[str, str], None]] = None) -> Tuple[bool, Optional[str], Optional[str]]:
    try:
        cred = get_steam()
    except Exception as exc:
        return False, None, f"读取 Steam 配置失败: {type(exc).__name__}"
    if not isinstance(cred, dict):
        return False, None, "Steam 配置格式无效，请重新保存账号配置"
    cookies_str = cred.get("cookies", "")
    steam_id = cred.get("steam_id", "")
    if not cookies_str or not steam_id:
        return False, None, "未配置 Steam Cookie 或 steam_id"
    try:
        c = _cookies_to_dict(cookies_str)
    except (AttributeError, TypeError, ValueError):
        return False, None, "Steam Cookie 格式无效，请重新登录 Steam"
    if not c.get("steamLoginSecure"):
        return False, None, "Cookie 中无 steamLoginSecure，请重新登录 Steam"
    try:
        listing_index, err = _fetch_listing_index(c)
        if listing_index is None:
            return False, None, err or "读取 Steam 在售列表失败"
        info = listing_index.get(assetid)
        if not info:
            return False, None, f"未找到 assetid {assetid} 对应的上架记录，请确认该物品在「我的上架」中"
        listing_id = info["listingid"]
        classid = info.get("classid") or ""
        instanceid = info.get("instanceid") or "0"
        appid = info.get("appid", "730")
        contextid = info.get("contextid", "2")
        session = create_market_session(cookies_str, steam_id)
        if not classid and name:
            try:
                from steam.inventory import CS2_APP_ID, CS2_CONTEXT_MAIN
                inv_r = session.get(
                    f"https://steamcommunity.com/inventory/{steam_id}/{CS2_APP_ID}/{CS2_CONTEXT_MAIN}",
                    params={"l": "english", "count": 5000}, timeout=20
                )
                if inv_r.status_code == 200:
                    inv = inv_r.json()
                    if inv.get("success") == 1:
                        desc_map = {}
                        for d in inv.get("descriptions") or []:
                            cid = d.get("classid")
                            if cid:
                                iid = str(d.get("instanceid") or "0")
                                mhn = (d.get("market_hash_name") or d.get("name") or "").strip()
                                desc_map[(str(cid), iid)] = mhn
                        name_lower = name.strip().lower()
                        for a in inv.get("assets") or []:
                            cid, iid = str(a.get("classid", "")), str(a.get("instanceid") or "0")
                            mhn = desc_map.get((cid, iid), "")
                            if name_lower and mhn and name_lower in mhn.lower():
                                classid, instanceid = cid, iid
                                break
            except Exception:
                pass
        if not classid:
            return False, None, "无法获取物品的 classid/instanceid，请先打开 Steam 市场「我的上架」页确认该物品在售"
        set_before = _get_assetids_by_class_instance(session, steam_id, appid, contextid, classid, instanceid)
        if set_before is None:
            return False, None, "下架前读取 Steam 库存失败，尚未提交下架请求，请稍后重试"
        if log_fn:
            log_fn("已获取下架前库存 assetid 集合", "info")
        ok, err = _cancel_sell_listing(c, listing_id)
        if not ok:
            return False, None, err
        if log_fn:
            log_fn("等待 3 秒让 Steam 后端刷新库存…", "info")
        jittered_sleep(3)
        new_ids = set()
        inventory_checked = False
        for attempt in range(3):
            set_after = _get_assetids_by_class_instance(session, steam_id, appid, contextid, classid, instanceid)
            if set_after is None:
                if attempt < 2:
                    jittered_sleep(2)
                continue
            inventory_checked = True
            new_ids = set_after - set_before
            if len(new_ids) == 1:
                break
            if attempt < 2:
                jittered_sleep(2)
        if not inventory_checked:
            warning = "下架请求已提交，但 Steam 库存暂时无法读取，结果尚未确认；请刷新市场状态，勿立即重复下架"
            if log_fn:
                log_fn(warning, "warn")
            return True, None, warning
        if len(new_ids) == 1:
            new_assetid = next(iter(new_ids))
            if log_fn:
                log_fn(f"下架成功，新 assetid={new_assetid}", "info")
            return True, new_assetid, None
        if len(new_ids) == 0:
            if log_fn:
                log_fn("下架成功但库存中未检测到新 assetid，已清空本地 assetid，请使用「同步售出/持有」补全", "warn")
            return True, None, None
        return False, None, f"下架后新 assetid 数量异常: {len(new_ids)} (期望 1)"
    except Exception as e:
        return False, None, str(e)[:150]
