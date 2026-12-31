import json
import time
from typing import Callable, Dict, Optional, Set, Tuple
from urllib.parse import urlencode
import requests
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


def _market_id(value) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return ""
    text = str(value).strip()
    if not text or text == "0" or text.startswith("-"):
        return ""
    return text


def _action_data(payload: dict, label: str) -> dict:
    """Validate each envelope and retain pagination fields outside nested data."""
    metadata = {}
    node = payload
    for _ in range(6):
        if not isinstance(node, dict):
            raise ValueError(f"Steam {label}接口返回 data 格式异常")
        if "eResult" in node and _nonnegative_int(node["eResult"]) != 1:
            raise ValueError(f"Steam {label}接口返回 eResult={node['eResult']}")
        if "success" in node and node["success"] not in (True, "1"):
            raise ValueError(f"Steam {label}接口返回失败")
        for key in ("cTotal", "cTotalListings"):
            if key in node:
                count = _nonnegative_int(node[key])
                if count is None or count != metadata.get("cTotal", count):
                    raise ValueError(f"{key} 无效或与其他总数字段冲突")
                metadata["cTotal"] = count
        if "bMore" in node:
            flag = node["bMore"]
            if flag not in (True, False, "1", "0"):
                raise ValueError("bMore 格式异常")
            more = flag in (True, "1")
            if more != metadata.get("bMore", more):
                raise ValueError("bMore 字段冲突")
            metadata["bMore"] = more
        if "data" not in node:
            return {**node, **metadata}
        node = node["data"]
    raise ValueError(f"Steam {label}接口响应嵌套过深")


class _ActionPages:
    """Track the next fixed offset and whether Steam promised more rows."""

    def __init__(self, page_size: int):
        self.page_size = page_size
        self.start = 0
        self.total = None
        self.expect_rows = False

    def advance(self, data: dict, count: int) -> bool:
        total = data.get("cTotal", self.total)
        if self.total is not None and self.total != total:
            raise ValueError("分页总数变化")
        if self.expect_rows and not count:
            raise ValueError("分页提前返回空列表")
        end = self.start + count
        more = data.get("bMore")
        if total is not None:
            if end > total or (more is not None and more != (end < total)):
                raise ValueError(f"分页与总数不符（已读取 {end}，总数 {total}）")
            more = end < total
        if count > self.page_size or (more and count < self.page_size):
            raise ValueError(f"分页行数异常（起点 {self.start}，收到 {count} 行）")
        self.total = total
        self.start = end
        self.expect_rows = more is True
        # A full page without metadata needs a probe, which may legitimately be empty.
        return more if more is not None else count == self.page_size


def _action_listing_id(info: dict) -> str:
    listing = info.get("listing")
    for source in (listing, info):
        if not isinstance(source, dict):
            continue
        for key in ("listingid", "listing_id"):
            value = _market_id(source.get(key))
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
            value = _market_id(asset.get(key))
            if value:
                return value
    for source in (listing, info):
        if not isinstance(source, dict):
            continue
        for key in ("assetid", "asset_id"):
            value = _market_id(source.get(key))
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


def _add_listings(items, assetids, names, seen_listing_ids):
    if isinstance(items, dict):
        rows = items.items()
    elif isinstance(items, list):
        rows = (("", item) for item in items)
    else:
        raise ValueError("缺少有效的 rgItems 或 rgListings")
    for key, info in rows:
        if not isinstance(info, dict):
            raise ValueError("在售行格式异常")
        listing_id = _action_listing_id(info) or _market_id(key)
        if listing_id:
            if listing_id in seen_listing_ids:
                raise ValueError("在售 listingid 重复")
            seen_listing_ids.add(listing_id)
        aid = _action_listing_assetid(info)
        if not aid or aid in assetids:
            raise ValueError("在售行 assetid 缺失、无效或重复")
        assetids.add(aid)
        name = _action_listing_name(info)
        if name:
            names[aid] = name


def _legacy_assets(assets: dict) -> Dict[str, dict]:
    if assets == []:
        return {}
    if not isinstance(assets, dict):
        raise ValueError("旧版在售接口缺少有效的 assets")
    result = {}
    for contexts in assets.values():
        if not isinstance(contexts, dict):
            raise ValueError("旧版在售资产上下文格式异常")
        for items in contexts.values():
            if not isinstance(items, dict):
                raise ValueError("旧版在售资产列表格式异常")
            for key, details in items.items():
                if not isinstance(details, dict):
                    raise ValueError("旧版在售资产格式异常")
                aid = _market_id(details.get("id", key))
                if not aid or aid in result:
                    raise ValueError("旧版在售 assetid 无效或重复")
                result[aid] = details
    return result


def _fetch_legacy_listings(cookies, headers, debug_fn):
    r = _get_with_retry(MYLISTINGS_HTML_URL, {"tab": "sell"}, headers, cookies, debug_fn)
    if r is None or r.status_code != 200:
        return False, set(), "旧版 Steam 在售页面不可用", {}
    html = r.text or ""
    assetids = set()
    names = {}
    if "g_rgListingInfo" in html:
        listings = json.loads(_extract_js_var(html, "g_rgListingInfo"))
        assets = _legacy_assets(json.loads(_extract_js_var(html, "g_rgInventory")))
        _add_listings(listings, assetids, names, set())
    else:
        r = _get_with_retry(
            MYLISTINGS_URL, {"norender": "1", "start": "0", "count": "100"},
            {**headers, "Accept": "application/json"}, cookies, debug_fn,
        )
        if r is None or r.status_code != 200:
            return False, set(), "旧版 Steam 在售接口不可用", {}
        data = _action_data(r.json(), "旧版在售")
        if data.get("success") not in (True, "1"):
            return False, set(), "旧版 Steam 在售接口返回失败", {}
        assets = _legacy_assets(data.get("assets"))
        if "listings" in data:
            _add_listings(data["listings"], assetids, names, set())
        else:
            assetids.update(assets)
        if data.get("bMore"):
            return False, set(), "旧版 Steam 在售列表不完整", {}
        for key in ("total_count", "num_active_listings", "cTotal"):
            if key in data and _nonnegative_int(data[key]) != len(assetids):
                return False, set(), "旧版 Steam 在售列表不完整", {}
    for aid in assetids:
        name = _action_listing_name(assets.get(aid, {}))
        if name:
            names[aid] = name
    return True, assetids, "", names


def _fetch_my_listings_via_actions(
    cookies: dict, headers: dict, debug_fn: Optional[Callable[[str], None]]
) -> Tuple[bool, Set[str], str, Dict[str, str]]:
    """Read the complete active category in fixed 50-item steps."""
    assetids: Set[str] = set()
    names: Dict[str, str] = {}
    seen_listing_ids: Set[str] = set()
    pages = _ActionPages(MYLISTINGS_PAGE_SIZE)
    action_headers = {
        **headers,
        "Accept": "application/json, text/plain, */*",
        "X-Requested-With": "XMLHttpRequest",
        "x-valve-request-type": "queryAction",
    }
    for page in range(MYLISTINGS_MAX_PAGES):
        qp = json.dumps(
            [pages.start, MYLISTINGS_PAGE_SIZE, {"bGetAllData": True, "category": "active"}],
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
        # Only an unavailable endpoint can fall back. Never replace an
        # incomplete snapshot or a rejected request with legacy data.
        if page == 0 and r.status_code in (404, 405, 410):
            _debug(debug_fn, f"[mylistings] HTTP {r.status_code}，回退旧版页面解析")
            return _fetch_legacy_listings(cookies, headers, debug_fn)
        if r.status_code == 401:
            return False, set(), "未登录 Steam", {}
        if r.status_code != 200:
            return False, set(), f"HTTP {r.status_code}", {}
        try:
            payload = r.json()
        except Exception:
            return False, set(), "Steam 在售接口返回非 JSON", {}
        try:
            data = _action_data(payload, "在售")
            items = data.get("rgItems")
            if items is None:
                items = data.get("rgListings")
            _add_listings(items, assetids, names, seen_listing_ids)
            more = pages.advance(data, len(items))
        except ValueError as exc:
            return False, set(), f"Steam 在售接口第 {page + 1} 页异常: {exc}", {}
        if not more:
            return True, assetids, "", names
    return False, set(), "Steam 在售列表超过分页上限", {}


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
        ok, assetids, err, names = _fetch_my_listings_via_actions(c, headers, debug_fn)
        if ok:
            _debug(debug_fn, f"[mylistings] 在售 {len(assetids)} 个, 有名称 {len(names)} 个")
        return ok, assetids, err, names
    except Exception as e:
        _debug(debug_fn, f"[mylistings] 异常: {type(e).__name__}: {e}")
        return False, set(), str(e)[:120], {}


def _nonnegative_int(value) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.isdecimal():
        return int(value)
    return None


def _wallet_currency_id(currencyid) -> Optional[int]:
    """Steam market amounts carry currencyid = 2000 + wallet currency enum."""
    raw = _nonnegative_int(currencyid)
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
    try:
        return _action_data(payload, "历史"), ""
    except ValueError as exc:
        return None, str(exc)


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
    # History listings carry the sold asset. Some rgEvents put it on the row.
    assetid = _action_listing_assetid(listing) or _action_listing_assetid(raw)
    return {
        "event_type": _nonnegative_int(raw.get("event_type")),
        "time_event": raw.get("time_event"),
        "listingid": _action_listing_id(raw),
        "assetid": assetid,
        "description": description,
        "purchase": purchase,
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
        confirmed: Set[str] = set()
        seen_events = set()
        pages = _ActionPages(HISTORY_PAGE_SIZE)
        for page in range(HISTORY_MAX_PAGES):
            data, err = _fetch_history_page(c, headers, pages.start, HISTORY_PAGE_SIZE, debug_fn)
            if data is None:
                return False, {}, {}, err
            node = _find_history_node(data)
            if node is None:
                return False, {}, {}, "Steam 历史接口未返回事件列表"
            rows = _history_rows(node)
            try:
                more = pages.advance(node, len(rows))
            except ValueError as exc:
                return False, {}, {}, f"Steam 历史接口第 {page + 1} 页异常: {exc}"
            for raw in rows:
                if not isinstance(raw, dict):
                    return False, {}, {}, "Steam 历史接口返回的不是历史事件"
                event = _history_event(raw)
                # Only an explicit sale type confirms a sale. Other positive
                # event codes can coexist with sales in a complete history.
                if not event["event_type"]:
                    return False, {}, {}, "Steam 历史接口返回的不是历史事件（event_type 缺失或无效）"
                assetid = event["assetid"]
                event_key = (event["listingid"], event["time_event"], event["event_type"], assetid)
                if event_key in seen_events:
                    return False, {}, {}, "Steam 历史接口返回重复事件"
                seen_events.add(event_key)
                if event["event_type"] != SALE_EVENT_TYPE:
                    continue
                if not assetid:
                    return False, {}, {}, "Steam 历史成交行缺少有效的 assetid"
                # A sale is confirmed even when its price cannot be converted.
                confirmed.add(assetid)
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
                cents = _nonnegative_int(purchase.get("received_amount"))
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
            if not more:
                break
        else:
            return False, {}, {}, "Steam 历史列表超过分页上限"
        _debug(
            debug_fn,
            f"[myhistory] 售出资产 {len(confirmed)} 个, 可回读价格 {len(sold)} 条, "
            f"示例: {list(sold.items())[:5]}",
        )
        if sold_assetids_out is not None:
            sold_assetids_out.update(confirmed)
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
