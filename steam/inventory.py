from typing import List, Optional, Tuple
class SteamAuthExpired(Exception):
    pass
class SteamInventoryError(Exception):
    """The inventory read failed for a reason the caller has to surface."""
    pass
INVENTORY_APP_ID = 753
INVENTORY_CONTEXT_ID = 6
CS2_APP_ID = 730
CS2_CONTEXT_MAIN = 2
CS2_CONTEXT_SECONDARY = 16
def fetch_inventory(
    session,
    steam_id: str,
    app_id: int = INVENTORY_APP_ID,
    context_id: int = INVENTORY_CONTEXT_ID,
    *,
    count: int = 75,
    lang: str = "english",
) -> Optional[dict]:
    url = f"https://steamcommunity.com/inventory/{steam_id}/{app_id}/{context_id}"
    try:
        r = session.get(
            url,
            params={"l": lang, "count": count},
            timeout=15,
        )
        if r.status_code != 200:
            return None
        return r.json()
    except Exception:
        return None
def check_session_validity(data: dict) -> Tuple[bool, str]:
    if not data or data.get("success") != 1:
        return False, "API 请求失败 (success != 1)"
    assets = data.get("assets")
    total_count_exists = "total_inventory_count" in data
    if assets is None and not total_count_exists:
        return False, "Cookie 已失效 (assets=None 且无 total_inventory_count)"
    return True, "Session 有效"
def _fetch_full_context(
    session,
    steam_id: str,
    app_id: int,
    context_id: int,
    *,
    count: int = 75,
    lang: str = "english",
) -> Optional[Tuple[List[dict], List[dict]]]:
    import time
    from utils.delay import jittered_sleep
    url = f"https://steamcommunity.com/inventory/{steam_id}/{app_id}/{context_id}"
    all_assets: List[dict] = []
    descriptions_map: dict = {}
    last_assetid: Optional[str] = None
    _429_attempts = 0
    _MAX_429_RETRIES = 3
    _5xx_attempts = 0
    _MAX_5XX_RETRIES = 2
    while True:
        params = {
            "l": lang,
            "count": str(count),
            "preserve_bbcode": "1",
            "raw_asset_properties": "1",
        }
        if last_assetid:
            params["start_assetid"] = last_assetid
        try:
            r = session.get(url, params=params, timeout=15)
        except SteamAuthExpired:
            raise
        except Exception as exc:
            from steam.request_policy import SteamMarketCooldownActive

            if isinstance(exc, SteamMarketCooldownActive):
                raise SteamInventoryError(str(exc)) from exc
            raise SteamInventoryError(
                f"读取 Steam 库存异常: {type(exc).__name__}"
            ) from exc
        if r.status_code == 403:
            raise SteamAuthExpired()
        if r.status_code == 429:
            _429_attempts += 1
            if _429_attempts > _MAX_429_RETRIES:
                raise SteamInventoryError(
                    f"Steam 库存接口连续 HTTP 429，已停止自动重试（appid={app_id} context={context_id}）"
                )
            jittered_sleep(10 * (2 ** (_429_attempts - 1)))
            continue
        if 500 <= r.status_code < 600:
            # Steam's inventory endpoint intermittently answers 5xx; a bounded
            # retry keeps a transient server error from failing the whole scan.
            _5xx_attempts += 1
            if _5xx_attempts <= _MAX_5XX_RETRIES:
                jittered_sleep(2 * _5xx_attempts)
                continue
            raise SteamInventoryError(
                f"Steam 库存接口返回 HTTP {r.status_code}，已重试 {_MAX_5XX_RETRIES} 次"
                f"（appid={app_id} context={context_id}）"
            )
        if r.status_code != 200:
            raise SteamInventoryError(
                f"Steam 库存接口返回 HTTP {r.status_code}（appid={app_id} context={context_id}）"
            )
        try:
            data = r.json()
        except Exception:
            if r.text and "login" in r.text.lower()[:8000]:
                raise SteamAuthExpired()
            raise SteamInventoryError(
                f"Steam 库存接口返回非 JSON（appid={app_id} context={context_id}）"
            )
        valid, msg = check_session_validity(data)
        if not valid:
            raise SteamAuthExpired()
        current_assets = data.get("assets") or []
        current_descs = data.get("descriptions") or []
        # Steam returns per-item wear/seed separately from descriptions. Keep
        # these tied to the exact asset and context across pagination.
        properties = {
            (str(row.get("contextid")), str(row.get("assetid"))): row.get("asset_properties")
            for row in (data.get("asset_properties") or []) if isinstance(row, dict)
        }
        for asset in current_assets:
            props = properties.get((str(asset.get("contextid")), str(asset.get("assetid"))))
            if isinstance(props, list):
                asset["asset_properties"] = props
        if not current_assets:
            break
        all_assets.extend(current_assets)
        for d in current_descs:
            cid = d.get("classid")
            if cid:
                iid = d.get("instanceid", "0")
                descriptions_map[(str(cid), str(iid))] = d
        more_items = data.get("more_items", 0) == 1
        if not more_items:
            break
        last_assetid = data.get("last_assetid")
        if not last_assetid and current_assets:
            last_assetid = current_assets[-1].get("assetid")
        if not last_assetid:
            break
        jittered_sleep(1)
    return all_assets, list(descriptions_map.values())
def fetch_cs2_inventory(
    session,
    steam_id: str,
    *,
    lang: str = "english",
    count: int = 75,
) -> Optional[dict]:
    from concurrent.futures import ThreadPoolExecutor, as_completed
    combined_assets: List[dict] = []
    combined_descs: List[dict] = []
    def _fetch_ctx(context_id: int):
        return _fetch_full_context(session, steam_id, CS2_APP_ID, context_id, count=count, lang=lang)
    results = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        future_main = pool.submit(_fetch_ctx, CS2_CONTEXT_MAIN)
        future_sec = pool.submit(_fetch_ctx, CS2_CONTEXT_SECONDARY)
        for ctx_name, fut in [("main", future_main), ("secondary", future_sec)]:
            try:
                results[ctx_name] = fut.result()
            except SteamAuthExpired:
                return {"auth_expired": True}
            except SteamInventoryError:
                # Surface the real reason instead of reporting a generic failure.
                raise
            except Exception as exc:
                raise SteamInventoryError(
                    f"读取 Steam 库存异常: {type(exc).__name__}"
                ) from exc
    for key in ("main", "secondary"):
        ctx_data = results.get(key)
        if ctx_data:
            a, d = ctx_data
            combined_assets.extend(a)
            combined_descs.extend(d)
    # An empty inventory is a valid state, not a failure.
    unique_desc = {}
    for d in combined_descs:
        cid = d.get("classid")
        if cid:
            iid = d.get("instanceid", "0")
            unique_desc[(str(cid), str(iid))] = d
    return {
        "assets": combined_assets,
        "descriptions": list(unique_desc.values()),
        "total_count": len(combined_assets),
    }
def find_asset_by_name(data: Optional[dict], item_name: str) -> Optional[dict]:
    if not data:
        return None
    descriptions = data.get("descriptions") or []
    assets_list = data.get("assets") or []
    class_id = next((d["classid"] for d in descriptions if d.get("name") == item_name), None)
    if not class_id:
        return None
    asset = next((a for a in assets_list if a.get("classid") == class_id), None)
    if not asset:
        return None
    return {
        "assetid": asset["assetid"],
        "appid": asset["appid"],
        "contextid": asset["contextid"],
        "classid": asset["classid"],
    }
