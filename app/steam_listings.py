import json
import time
from typing import Callable, Dict, Optional, Set, Tuple
from urllib.parse import urlencode
import requests
STEAM_REQUEST_TIMEOUT = 25
STEAM_REQUEST_TIMEOUT = 25
STEAM_REQUEST_RETRIES = 2
STEAM_REQUEST_RETRY_DELAY = 3
from utils.proxy_manager import get_proxy_manager
from steam.request_policy import check_steam_market_cooldown, steam_market_cooldown
from steam.session import get_market
try:
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
except Exception:
    pass
MYLISTINGS_URL = "https://steamcommunity.com/market/mylistings/"
MYLISTINGS_HTML_URL = "https://steamcommunity.com/market/mylistings/"
MARKET_ACTIONS_URL = "https://steamcommunity.com/market/actions"
MYLISTINGS_PAGE_SIZE = 50
MYLISTINGS_MAX_PAGES = 200
HISTORY_PAGE_SIZE = 100
HISTORY_MAX_PAGES = 400
SALE_EVENT_TYPE = 3
CURRENCYID_BASE = 2000
RETRY_STATUS_CODES = (502, 503, 504)
def _get_with_retry(url: str, params: dict, headers: dict, cookies: dict, debug_fn: Optional[Callable[[str], None]]) -> requests.Response:
    last_err = None
    pm = get_proxy_manager()
    full_url = f"{url}?{urlencode(params)}" if params else url
    for attempt in range(STEAM_REQUEST_RETRIES + 1):
        check_steam_market_cooldown()
        try:
            proxies = pm.get_proxies_for_request(failed=(attempt > 0))
            if proxies:
                _debug(debug_fn, f"[Steam 请求] 正在使用代理池 {proxies.get('http')} 访问: {url}")
            # Steam's rebuilt market answers HTTP 429 to plain requests clients,
            # so market reads must go through the browser-impersonating session.
            r = get_market(
                full_url,
                headers=headers,
                cookies=cookies,
                proxies=proxies,
                timeout=STEAM_REQUEST_TIMEOUT,
                verify=False,
            )
            if r.status_code == 429:
                steam_market_cooldown.defer(r.headers.get("Retry-After"))
                return r
            if r.status_code in RETRY_STATUS_CODES and attempt < STEAM_REQUEST_RETRIES:
                _debug(debug_fn, f"[Steam 请求] HTTP {r.status_code}，{STEAM_REQUEST_RETRY_DELAY}s 后重试 ({attempt + 1}/{STEAM_REQUEST_RETRIES})")
                time.sleep(STEAM_REQUEST_RETRY_DELAY)
                continue
            return r
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError, requests.exceptions.ProxyError) as e:
            last_err = e
            if attempt < STEAM_REQUEST_RETRIES:
                _debug(debug_fn, f"[Steam 请求] {type(e).__name__}，{STEAM_REQUEST_RETRY_DELAY}s 后重试 ({attempt + 1}/{STEAM_REQUEST_RETRIES})")
                time.sleep(STEAM_REQUEST_RETRY_DELAY)
            else:
                raise
    if last_err:
        raise last_err
    return None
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
def _extract_js_var(html: str, var_name: str) -> str:
    prefix = f"var {var_name} = "
    i = html.find(prefix)
    if i < 0:
        return ""
    i += len(prefix)
    if i >= len(html) or html[i] != "{":
        return ""
    depth = 0
    start = i
    j = i
    while j < len(html):
        ch = html[j]
        if ch == "{":
            depth += 1
            j += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return html[start : j + 1]
            j += 1
        elif ch in ('"', "'"):
            q = ch
            k = j + 1
            while k < len(html):
                if html[k] == "\\":
                    k += 2
                    continue
                if html[k] == q:
                    k += 1
                    break
                k += 1
            j = k
        else:
            j += 1
    return ""
def _debug(debug_fn: Optional[Callable[[str], None]], msg: str) -> None:
    if debug_fn:
        debug_fn(msg)
def _parse_assets_730_2(market_data: dict, debug_fn: Optional[Callable[[str], None]] = None) -> Dict[str, dict]:
    assets_dict = (market_data.get("assets") or {}).get("730", {}).get("2", {})
    if not isinstance(assets_dict, dict):
        return {}
    out = {}
    for aid, info in assets_dict.items():
        if not isinstance(info, dict):
            continue
        canonical_id = str((info.get("id") or aid)).strip()
        if canonical_id:
            out[canonical_id] = info
    return out
def _parse_sell_listings_from_html(html: str, debug_fn: Optional[Callable[[str], None]] = None) -> Tuple[Set[str], Dict[str, str]]:
    assetids: Set[str] = set()
    name_by_assetid: Dict[str, str] = {}
    listing_js = _extract_js_var(html, "g_rgListingInfo")
    inventory_js = _extract_js_var(html, "g_rgInventory")
    if not listing_js or not inventory_js:
        return assetids, name_by_assetid
    try:
        listings = json.loads(listing_js)
    except (json.JSONDecodeError, TypeError):
        return assetids, name_by_assetid
    try:
        inventory = json.loads(inventory_js)
    except (json.JSONDecodeError, TypeError):
        inventory = {}
    item_db: Dict[str, dict] = {}
    for appid, ctx_dict in (inventory if isinstance(inventory, dict) else {}).items():
        if not isinstance(ctx_dict, dict):
            continue
        for ctx, asset_dict in ctx_dict.items():
            if not isinstance(asset_dict, dict):
                continue
            for aid, details in asset_dict.items():
                if isinstance(details, dict):
                    item_db[str(aid)] = details
    for list_id, info in (listings if isinstance(listings, dict) else {}).items():
        if not isinstance(info, dict):
            continue
        asset = info.get("asset")
        if not isinstance(asset, dict):
            continue
        aid = str(asset.get("id", "")).strip()
        if not aid:
            continue
        assetids.add(aid)
        details = item_db.get(aid, {})
        h = (details.get("market_hash_name") or "").strip()
        if h:
            name_by_assetid[aid] = h
    return assetids, name_by_assetid
def _iter_action_listing_items(data: dict):
    """Yield (listingid, item) from either the new rgItems or legacy rgListings shape."""
    items = data.get("rgItems")
    if items is None:
        items = data.get("rgListings")
    if isinstance(items, dict):
        for key, info in items.items():
            if isinstance(info, dict):
                yield str(key), info
    elif isinstance(items, list):
        for info in items:
            if isinstance(info, dict):
                yield "", info


def _action_listing_id(info: dict) -> str:
    listing = info.get("listing")
    for source in (listing, info):
        if not isinstance(source, dict):
            continue
        for key in ("listingid", "listing_id"):
            value = str(source.get(key) or "").strip()
            if value:
                return value
    return ""


def _action_listing_assetid(info: dict) -> str:
    listing = info.get("listing")
    assets = [info.get("asset")]
    if isinstance(listing, dict):
        assets.append(listing.get("asset"))
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        for key in ("id", "assetid"):
            value = str(asset.get(key) or "").strip()
            if value:
                return value
    for source in (listing, info):
        if not isinstance(source, dict):
            continue
        for key in ("assetid", "asset_id"):
            value = str(source.get(key) or "").strip()
            if value:
                return value
    return ""


def _action_listing_name(info: dict) -> str:
    for source in (info.get("description"), info.get("asset"), info):
        if not isinstance(source, dict):
            continue
        for key in ("market_hash_name", "market_name", "name"):
            value = str(source.get(key) or "").strip()
            if value:
                return value
    return ""


def _fetch_my_listings_via_actions(
    cookies: dict, headers: dict, debug_fn: Optional[Callable[[str], None]]
) -> Tuple[bool, Set[str], str, Dict[str, str]]:
    """Read active sell listings from the post-2026-11 Steam market query action.

    Steam retired /market/mylistings/ (now HTTP 404) when the market was rebuilt.
    The replacement is GET /market/actions?q=QueryMyListings, which must be paged
    in fixed 50-item steps and returns {"data":{"eResult":1,"rgItems":[],"cTotal":N}}.
    """
    assetids: Set[str] = set()
    name_by_assetid: Dict[str, str] = {}
    seen_listing_ids: Set[str] = set()
    total: Optional[int] = None
    start = 0
    action_headers = {
        **headers,
        "Accept": "application/json, text/plain, */*",
        "X-Requested-With": "XMLHttpRequest",
        "x-valve-request-type": "queryAction",
    }
    for _ in range(MYLISTINGS_MAX_PAGES):
        qp = json.dumps(
            [start, MYLISTINGS_PAGE_SIZE, {"bGetAllData": True, "category": "active"}],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        r = _get_with_retry(
            MARKET_ACTIONS_URL,
            {"q": "QueryMyListings", "qp": qp},
            action_headers,
            cookies,
            debug_fn,
        )
        if r is None:
            return False, set(), "Steam 在售接口无响应", {}
        if r.status_code == 401:
            return False, set(), "未登录 Steam", {}
        if r.status_code != 200:
            return False, set(), f"HTTP {r.status_code}", {}
        try:
            payload = r.json()
        except Exception:
            return False, set(), "Steam 在售接口返回非 JSON", {}
        if not isinstance(payload, dict):
            return False, set(), "Steam 在售接口返回格式异常", {}
        data = payload.get("data")
        if not isinstance(data, dict):
            data = payload
        e_result = data.get("eResult")
        if e_result is not None:
            try:
                if int(e_result) != 1:
                    return False, set(), f"Steam 在售接口返回 eResult={e_result}", {}
            except (TypeError, ValueError):
                return False, set(), f"Steam 在售接口返回 eResult={e_result}", {}
        if total is None:
            raw_total = data.get("cTotal", data.get("cTotalListings"))
            try:
                total = int(raw_total)
            except (TypeError, ValueError):
                total = 0
        page_items = 0
        for key, info in _iter_action_listing_items(data):
            page_items += 1
            listing_id = _action_listing_id(info) or key
            if listing_id:
                if listing_id in seen_listing_ids:
                    continue
                seen_listing_ids.add(listing_id)
            aid = _action_listing_assetid(info)
            if not aid:
                continue
            assetids.add(aid)
            name = _action_listing_name(info)
            if name:
                name_by_assetid[aid] = name
        if page_items == 0:
            break
        if data.get("bMore") is False:
            break
        start += MYLISTINGS_PAGE_SIZE
        if total and start >= total:
            break
    if total and total > 0 and not assetids:
        # Steam reported listings but none carried an asset id. Treating that as
        # "nothing is listed" would make the sell pipeline double-list items.
        return False, set(), "Steam 在售接口未返回可用的 assetid", {}
    return True, assetids, "", name_by_assetid


def fetch_my_listings(cookies, debug_fn: Optional[Callable[[str], None]] = None) -> Tuple[bool, Set[str], str, Dict[str, str]]:
    try:
        c = _cookies_to_dict(cookies)
        if not c.get("steamLoginSecure"):
            _debug(debug_fn, "[mylistings] 无 steamLoginSecure，未登录")
            return False, set(), "未登录 Steam", {}
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/116.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }
        ok_actions, action_assetids, err_actions, action_names = _fetch_my_listings_via_actions(
            c, headers, debug_fn
        )
        if ok_actions:
            _debug(
                debug_fn,
                f"[mylistings] 新版在售接口 在售 {len(action_assetids)} 个, 有名称 {len(action_names)} 个",
            )
            return True, action_assetids, "", action_names
        _debug(debug_fn, f"[mylistings] 新版在售接口失败({err_actions})，回退旧版页面解析")
        r = _get_with_retry(MYLISTINGS_HTML_URL, {"tab": "sell"}, headers, c, debug_fn)
        if r.status_code != 200:
            return False, set(), err_actions or f"HTTP {r.status_code}", {}
        html = r.text or ""
        assetids, name_by_assetid = _parse_sell_listings_from_html(html, debug_fn)
        if not assetids and "g_rgListingInfo" not in html:
            headers["Accept"] = "application/json"
            r2 = _get_with_retry(MYLISTINGS_URL, {"norender": "1", "start": "0", "count": "100"}, headers, c, debug_fn)
            if r2.status_code == 200:
                data = r2.json() if r2.text else {}
                if data.get("success"):
                    parsed = _parse_assets_730_2(data, debug_fn)
                    if parsed:
                        assetids = set(parsed.keys())
                        name_by_assetid = {
                            aid: (p.get("market_hash_name") or p.get("name") or "").strip()
                            for aid, p in parsed.items()
                            if (p.get("market_hash_name") or p.get("name") or "").strip()
                        }
                        _debug(debug_fn, f"[mylistings] 在售 {len(assetids)} 个, 有名称 {len(name_by_assetid)} 个")
                        return True, assetids, "", name_by_assetid
                    for appid, ctx_dict in (data.get("assets") or {}).items():
                        if isinstance(ctx_dict, dict):
                            for ctx, asset_dict in ctx_dict.items():
                                if isinstance(asset_dict, dict):
                                    assetids.update(str(aid) for aid in asset_dict.keys())
                    _debug(debug_fn, f"[mylistings] 在售 {len(assetids)} 个")
                    return True, assetids, "", {}
        if not assetids:
            return False, set(), err_actions or "未解析到在售列表", {}
        _debug(debug_fn, f"[mylistings] 在售 {len(assetids)} 个, 有名称 {len(name_by_assetid)} 个")
        return True, assetids, "", name_by_assetid
    except Exception as e:
        _debug(debug_fn, f"[mylistings] 异常: {type(e).__name__}: {e}")
        return False, set(), str(e)[:120], {}


def _whole_cents(value) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def _wallet_currency_id(currencyid) -> Optional[int]:
    """Steam market amounts carry currencyid = 2000 + wallet currency enum."""
    raw = _whole_cents(currencyid)
    if raw is None or raw <= CURRENCYID_BASE:
        return None
    return raw - CURRENCYID_BASE


def _currency_code_from_id(currency_id: int) -> Optional[str]:
    from app.gift_engine import _CURRENCY_MAP

    info = _CURRENCY_MAP.get(currency_id)
    return info[0] if info else None


def _major_amount(currency_id: int, cents: int) -> float:
    from app.gift_engine import _NO_DIVIDE_CURRENCIES

    return float(cents) if currency_id in _NO_DIVIDE_CURRENCIES else cents / 100.0


def _history_rate_map() -> Dict[str, float]:
    try:
        from pathlib import Path

        base_dir = Path(__file__).resolve().parent.parent / "config"
        fx_file = base_dir / "exchange_rate.json"
        if fx_file.exists():
            with open(fx_file, "r", encoding="utf-8") as f:
                fx = json.load(f)
            if isinstance(fx, dict) and isinstance(fx.get("rates"), dict):
                return {
                    str(k).strip().upper(): float(v)
                    for k, v in fx["rates"].items()
                    if isinstance(v, (int, float))
                }
    except Exception:
        pass
    return {}


def _fetch_history_page(
    cookies: dict, headers: dict, start: int, count: int, debug_fn: Optional[Callable[[str], None]]
) -> Tuple[Optional[dict], str]:
    qp = json.dumps([start, count], ensure_ascii=False, separators=(",", ":"))
    r = _get_with_retry(
        MARKET_ACTIONS_URL, {"q": "QueryMyHistory", "qp": qp}, headers, cookies, debug_fn
    )
    if r is None:
        return None, "Steam 历史接口无响应"
    if r.status_code == 401:
        return None, "未登录 Steam"
    if r.status_code != 200:
        return None, f"HTTP {r.status_code}"
    try:
        payload = r.json()
    except Exception:
        return None, "Steam 历史接口返回非 JSON"
    if not isinstance(payload, dict):
        return None, "Steam 历史接口返回格式异常"
    data = payload.get("data")
    if not isinstance(data, dict):
        data = payload
    e_result = data.get("eResult")
    if e_result is not None:
        try:
            if int(e_result) != 1:
                return None, f"Steam 历史接口返回 eResult={e_result}"
        except (TypeError, ValueError):
            return None, f"Steam 历史接口返回 eResult={e_result}"
    return data, ""


def _find_history_node(data):
    """Return the dict that carries the history rows, regardless of nesting.

    The rebuilt market answers QueryMyHistory with rgItems/cTotal; older builds
    used rgEvents. Accept both, newest name first.
    """
    node = data
    for _ in range(5):
        if not isinstance(node, dict):
            return None
        if isinstance(node.get("rgItems"), list):
            return node
        if isinstance(node.get("rgEvents"), list):
            return node
        node = node.get("data")
    return None


def _history_rows(node) -> list:
    rows = node.get("rgItems")
    if not isinstance(rows, list):
        rows = node.get("rgEvents")
    return rows if isinstance(rows, list) else []


def _history_event(raw: dict) -> dict:
    """Normalise one history row into the fields the sale readback needs."""
    listing = raw.get("listing")
    listing = listing if isinstance(listing, dict) else {}
    description = raw.get("description")
    description = description if isinstance(description, dict) else {}
    purchase = raw.get("purchase")
    purchase = purchase if isinstance(purchase, dict) else {}
    asset = listing.get("asset")
    if not isinstance(asset, dict):
        asset = raw.get("asset")
    asset = asset if isinstance(asset, dict) else {}
    return {
        "event_type": raw.get("event_type"),
        "time_event": raw.get("time_event"),
        "listingid": str(listing.get("listingid") or raw.get("listingid") or "").strip(),
        "asset": asset,
        "description": description,
        "purchase": purchase,
        "recognisable": "event_type" in raw or bool(purchase),
    }


def fetch_my_history_sales(
    cookies,
    debug_fn: Optional[Callable[[str], None]] = None,
    sold_assetids_out: Optional[Set[str]] = None,
) -> Tuple[bool, Dict[str, float], Dict[str, str], str]:
    """Read confirmed Steam market sales from the post-2026-11 QueryMyHistory action.

    /market/myhistory/render/ was retired with the market rebuild and now answers
    HTTP 404. The replacement returns the rows in rgItems with a cTotal count and
    only accepts 50-aligned start offsets, so pages are requested 100 at a time.
    A sale is event_type 3 and the money lives in
    purchase.received_amount / purchase.received_currencyid.
    """
    try:
        c = _cookies_to_dict(cookies)
        if not c.get("steamLoginSecure"):
            _debug(debug_fn, "[myhistory] 无 steamLoginSecure，未登录")
            return False, {}, {}, "未登录 Steam"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/116.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "X-Requested-With": "XMLHttpRequest",
            "x-valve-request-type": "queryAction",
        }
        rate_map = _history_rate_map()
        sold: Dict[str, float] = {}
        sold_names: Dict[str, str] = {}
        sale_rows = 0
        seen_events: Set[str] = set()
        start = 0
        total = None
        for _ in range(HISTORY_MAX_PAGES):
            data, err = _fetch_history_page(c, headers, start, HISTORY_PAGE_SIZE, debug_fn)
            if data is None:
                return False, {}, {}, err
            node = _find_history_node(data)
            if node is None:
                keys = sorted(data.keys()) if isinstance(data, dict) else []
                _debug(debug_fn, f"[myhistory] 未找到事件列表, 响应字段: {keys[:20]}")
                return False, {}, {}, f"Steam 历史接口未返回事件列表（响应字段: {keys[:12]}）"
            if total is None:
                raw_total = node.get("cTotal", data.get("cTotal"))
                try:
                    total = int(raw_total)
                except (TypeError, ValueError):
                    total = 0
            rows = _history_rows(node)
            if not rows:
                break
            new_events = 0
            for raw in rows:
                if not isinstance(raw, dict):
                    continue
                event = _history_event(raw)
                if not event["recognisable"]:
                    sample = sorted(raw.keys())[:12]
                    _debug(debug_fn, f"[myhistory] 行不是历史事件, 字段: {sample}")
                    return False, {}, {}, f"Steam 历史接口返回的不是历史事件（行字段: {sample}）"
                event_key = f"{event['listingid']}|{event['time_event']}"
                if event_key in seen_events:
                    continue
                seen_events.add(event_key)
                new_events += 1
                if event["event_type"] != SALE_EVENT_TYPE:
                    continue
                asset = event["asset"]
                assetid = str(asset.get("id") or asset.get("assetid") or "").strip()
                if not assetid:
                    continue
                sale_rows += 1
                # Preserve the authoritative sale signal even when the price cannot
                # be converted; the caller can show "price pending".
                if sold_assetids_out is not None:
                    sold_assetids_out.add(assetid)
                description = event["description"]
                if description:
                    name = str(
                        description.get("market_hash_name")
                        or description.get("market_name")
                        or description.get("name")
                        or ""
                    ).strip()
                    if name:
                        sold_names[assetid] = name
                purchase = event["purchase"]
                if not purchase:
                    continue
                cents = _whole_cents(purchase.get("received_amount"))
                currency_id = _wallet_currency_id(purchase.get("received_currencyid"))
                if cents is None or cents <= 0 or currency_id is None:
                    _debug(debug_fn, f"[myhistory] 成交金额或币种缺失，跳过价格回读: assetid={assetid}")
                    continue
                cur_code = _currency_code_from_id(currency_id)
                if not cur_code:
                    _debug(debug_fn, f"[myhistory] 未知币种 ID {currency_id}，跳过价格回读")
                    continue
                raw_amount = _major_amount(currency_id, cents)
                cny_raw = raw_amount
                if cur_code != "CNY":
                    rate = rate_map.get(cur_code)
                    if not rate or rate <= 0:
                        _debug(debug_fn, f"[myhistory] 缺少 {cur_code} 汇率，跳过该条价格回读")
                        continue
                    cny_raw = raw_amount * rate
                sold[assetid] = round(cny_raw * 1.15, 2)
            if new_events == 0:
                break
            start += HISTORY_PAGE_SIZE
            if total and start >= total:
                break
        _debug(
            debug_fn,
            f"[myhistory] 售出事件 {sale_rows} 条, 可回读价格 {len(sold)} 条, "
            f"示例: {list(sold.items())[:5]}",
        )
        return True, sold, sold_names, ""
    except Exception as e:
        _debug(debug_fn, f"[myhistory] 异常: {type(e).__name__}: {e}")
        return False, {}, {}, str(e)[:120]


def fetch_my_history_sold(
    cookies,
    debug_fn: Optional[Callable[[str], None]] = None,
    sold_assetids_out: Optional[Set[str]] = None,
) -> Tuple[bool, Dict[str, float], str]:
    ok, sold, _names, err = fetch_my_history_sales(cookies, debug_fn, sold_assetids_out)
    return ok, sold, err
