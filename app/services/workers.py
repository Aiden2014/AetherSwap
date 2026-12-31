"""
Background worker threads – extracted from api.py.
Contains holdings report, receive, listing check, exchange rate,
and account region sync workers.
"""
import json
import time
from pathlib import Path
from typing import Optional
from app.state import (
    get_status,
    get_purchases,
    is_steam_background_allowed,
    log,
    set_buff_auth_expired,
    set_buff_verification_required,
    set_inventory,
    update_purchase,
    update_purchase_by_id,
)
from app.config_loader import (
    get_buff_credentials,
    get_steam_credentials,
    load_app_config_validated,
)
from app.notify import send_pushplus, build_holdings_report_content, compute_holdings_stats
from app.inventory_cs2 import scan_cs2_inventory
from app.inventory_holdings import SOLD_PENDING_PRICE, is_holding, positive_price
from app.accounts import get_current_account, update_account
_HOLDINGS_REPORT_LAST_FILE = Path(__file__).resolve().parent.parent.parent / "config" / "holdings_report_last.json"
_HOLDINGS_REPORT_WAIT_INTERVAL = 60
_HOLDINGS_REPORT_WAIT_MAX = 30 * 60
_worker_alert_last: dict = {}  
_WORKER_ALERT_COOLDOWN = 3600  
def _worker_alert(worker_name: str, error: Exception) -> None:
    """发送 PushPlus 告警，每个 worker 每小时至多发一次。"""
    now = time.time()
    last = _worker_alert_last.get(worker_name, 0.0)
    if now - last < _WORKER_ALERT_COOLDOWN:
        return
    try:
        cfg = load_app_config_validated()
        token = (cfg.get("notify") or {}).get("pushplus_token", "") or ""
        if not token:
            return
        msg = str(error)[:200] if error else "未知异常"
        send_pushplus(token, f"[Worker异常] {worker_name}", f"后台任务 <b>{worker_name}</b> 发生异常，已自动重试。<br>错误信息：{msg}")
        _worker_alert_last[worker_name] = now
        log(f"[{worker_name}] 异常告警已发送", "info", category="alert")
    except Exception:
        pass
def _load_last_pl_pct() -> Optional[float]:
    try:
        if _HOLDINGS_REPORT_LAST_FILE.exists():
            with open(_HOLDINGS_REPORT_LAST_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                v = data.get("pl_pct")
                return float(v) if v is not None else None
    except Exception:
        pass
    return None
def _save_last_pl_pct(pl_pct: float) -> None:
    try:
        _HOLDINGS_REPORT_LAST_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(_HOLDINGS_REPORT_LAST_FILE, "w", encoding="utf-8") as f:
            json.dump({"pl_pct": pl_pct}, f)
    except Exception:
        pass

def _priced_holdings() -> list:
    from app.shared_market import batch_fetch_prices

    holdings = [p.copy() for p in get_purchases() if is_holding(p)]
    names = {(p.get("name") or "").strip() for p in holdings}
    names.discard("")
    if not names:
        return []
    prices = batch_fetch_prices(names)
    for purchase in holdings:
        name = (purchase.get("name") or "").strip()
        if prices.get(name) is None:
            return []
        purchase["current_market_price"] = prices[name]
        if purchase.get("market_price") is not None:
            purchase["market_price"] = round(float(purchase["market_price"]), 2)
    return holdings


def run_holdings_report_once(force: bool = False) -> bool:
    if not force and not is_steam_background_allowed():
        return False
    cfg = load_app_config_validated()
    notify_cfg = cfg.get("notify") or {}
    token = (notify_cfg.get("pushplus_token") or "").strip()
    if not token:
        return False
    resell_ratio = float(cfg.get("pipeline", {}).get("resell_ratio", 0.85))
    if resell_ratio <= 0:
        resell_ratio = 0.85
    holdings = _priced_holdings()
    if not holdings:
        return False
    _, _, _, _, pl_pct, _ = compute_holdings_stats(holdings, resell_ratio)
    if not force:
        drop_threshold_pct = float(notify_cfg.get("holdings_report_change_threshold_pct", 20) or 20)
        last_pl_pct = _load_last_pl_pct()
        if last_pl_pct is None:
            if pl_pct is not None:
                _save_last_pl_pct(pl_pct)
            return False
        if pl_pct is None:
            return False
        drop = last_pl_pct - pl_pct  
        if drop < drop_threshold_pct:
            return False
    content = build_holdings_report_content(holdings, resell_ratio)
    ok = send_pushplus(token, "持有饰品紧急回报" if not force else "持有饰品定时回报", content)
    if ok and pl_pct is not None:
        _save_last_pl_pct(pl_pct)
    return ok
def holdings_report_worker() -> None:
    """定时回报 worker（holdings_report_interval_hours > 0 才运行）.
    定时回报不受跌幅限制，每隔设定小时强制推送一次。
    紧急回报另由 run_holdings_report_once(force=False) 负责（在有新市场价时自动触发）。
    """
    first_run = True
    while True:
        try:
            cfg = load_app_config_validated()
            n = cfg.get("notify") or {}
            interval_h = int(n.get("holdings_report_interval_hours", 0) or 0)
            if interval_h <= 0:
                first_run = True
                time.sleep(3600)
                continue
            if first_run:
                first_run = False
                time.sleep(60)
            else:
                time.sleep(interval_h * 3600)
            while not is_steam_background_allowed():
                time.sleep(60)
            run_holdings_report_once(force=True)
        except Exception:
            time.sleep(60)
_EXCHANGE_RATE_FILE = Path(__file__).resolve().parent.parent.parent / "config" / "exchange_rate.json"
def _fetch_exchange_rates(base: str = "CNY", targets: Optional[list] = None) -> Optional[dict]:
    try:
        import requests
        from utils.proxy_manager import get_proxy_manager
        pm = get_proxy_manager()
        proxies = pm.get_proxies_for_request()  
        url = f"https://open.er-api.com/v6/latest/{base}"
        from app.state import log
        if proxies:
            log(f"exchange_rate: 正在使用代理 {proxies.get('http')} 访问: {url}", "debug", category="exchange_rate")
        r = requests.get(url, timeout=10, proxies=proxies)
        data = r.json()
        if data.get("result") != "success":
            return None
        all_rates = data.get("rates") or {}
        if not targets:
            return {}  
        out = {}
        for code in targets:
            if code not in all_rates:
                continue
            rate_val = all_rates[code]
            if not rate_val:
                continue
            out[code] = 1.0 / float(rate_val)
        return out or None
    except Exception:
        return None
def _save_exchange_rates(rates: dict, base: str = "CNY") -> None:
    try:
        from datetime import datetime, timezone
        _EXCHANGE_RATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "base": base,
            "rates": rates,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        with open(_EXCHANGE_RATE_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    except Exception:
        return
def exchange_rate_worker() -> None:
    while True:
        try:
            cfg = load_app_config_validated()
            sys_cfg = cfg.get("system") or {}
            interval_h = float(sys_cfg.get("exchange_rate_refresh_hours") or 0)
            if interval_h <= 0:
                log("exchange_rate: 已关闭, system.exchange_rate_refresh_hours<=0", "debug", category="exchange_rate")
                time.sleep(3600)
                continue
            targets = [
                "USD", "INR", "RUB", "HKD", "EUR",
                "KZT", "UAH", "PKR", "TRY", "ARS", "AZN",
                "VND", "IDR", "BRL", "CLP", "JPY", "PHP",
            ]
            log(f"exchange_rate: 开始获取, 间隔={interval_h} 小时, 目标={','.join(targets)}", "debug", category="exchange_rate")
            rates = _fetch_exchange_rates("CNY", targets)
            if rates is not None:
                _save_exchange_rates(rates, "CNY")
                preview = ", ".join(f"{k}={v:.4f}" for k, v in rates.items())
                log(f"exchange_rate: 已更新 {len(rates)} 个币种: {preview}", "debug", category="exchange_rate")
            else:
                log("exchange_rate: 获取失败或无有效结果", "error", category="exchange_rate")
            time.sleep(max(1, int(interval_h * 3600)))
        except Exception as e:
            log(f"exchange_rate: worker 异常 {type(e).__name__}: {e}, 5 分钟后重试", "error", category="exchange_rate")
            time.sleep(300)
_BUFF_RECONCILIATION_REQUIRED_STEPS = frozenset(
    {
        "BUFF_WRITE_RESULT_UNKNOWN",
        "BUFF_ORDER_CREATED_PENDING",
        "BUFF_COOLING_DOWN",
        "PIPELINE_UNEXPECTED_ERROR",
    }
)


def _buff_background_request_is_safe() -> bool:
    """BUFF background reads must never overlap a buy pipeline or checkout."""

    from app.pipeline import is_shutdown_pending
    from app.services.buff_checkout_guard import get_unresolved_checkout

    if is_shutdown_pending() or get_unresolved_checkout() is not None:
        return False
    status = get_status() or {}
    return (
        status.get("status") != "running"
        and status.get("step") != "CHECKOUT_PENDING"
        and status.get("step") not in _BUFF_RECONCILIATION_REQUIRED_STEPS
        and not status.get("buff_auth_expired")
        and not status.get("buff_verification_required")
    )


def receive_worker() -> None:
    from app.receive_flow import try_receive_once
    from app.receipt_sync import needs_receipt_sync, sync_received_purchases
    from app.services.buff_auth import get_buff_auth_lock
    from app.services.buff_client import create_buff_client_from_config
    from app.services.buff_checkout_guard import buff_activity_guard
    from buff import (
        BuffAuthExpired,
        BuffRateLimited,
        BuffRequestBlocked,
        BuffVerificationRequired,
    )

    buff_client = None
    while True:
        try:
            cfg = load_app_config_validated()
            interval = max(10, int(cfg.get("pipeline", {}).get("receive_poll_interval_seconds", 30) or 30))
            time.sleep(interval)
            if not is_steam_background_allowed() or not _buff_background_request_is_safe():
                continue
            # Hold the complete receive transaction (BUFF task lookup, Steam
            # offer acceptance and DB update) outside pipeline start/import/
            # data reset.  The inner BuffClient calls are re-entrant.
            with get_buff_auth_lock():
                with buff_activity_guard():
                    if (
                        not is_steam_background_allowed()
                        or not _buff_background_request_is_safe()
                    ):
                        continue
                    purchases = get_purchases()
                    if not any(
                        (p.get("pending_receipt") and not p.get("assetid"))
                        or needs_receipt_sync(p)
                        for p in purchases
                    ):
                        continue
                    credentials = get_buff_credentials() or {}
                    if not credentials.get("cookies"):
                        continue
                    if buff_client is None:
                        buff_client = create_buff_client_from_config(
                            credentials,
                            cfg,
                        )
                    sync_received_purchases(
                        buff_client, get_purchases, update_purchase_by_id,
                        str((get_steam_credentials() or {}).get("steam_id") or ""),
                        game=(cfg.get("buff") or {}).get("game", "csgo"),
                        scan_inventory=scan_cs2_inventory,
                        log_fn=lambda message, level: log(message, level, category="receive"),
                    )
                    n = try_receive_once(
                        get_purchases,
                        update_purchase,
                        lambda: buff_client,
                        get_steam_credentials,
                        scan_inventory=scan_cs2_inventory,
                        update_purchase_by_id=update_purchase_by_id,
                    )
            if n > 0:
                log(f"receive_worker: 本轮收取到 {n} 件物品", "info", category="receive")
        except BuffRateLimited as e:
            log(f"receive_worker: Buff 请求处于限流冷却: {e}", "warn", category="receive")
            time.sleep(min(60, max(1, int(e.retry_after))))
        except BuffVerificationRequired as e:
            set_buff_verification_required(True, str(e))
            log(f"receive_worker: Buff 需要安全验证: {e}", "warn", category="receive")
            time.sleep(60)
        except BuffAuthExpired:
            set_buff_auth_expired(True)
            log("receive_worker: Buff 登录已失效，暂停待收货查询", "warn", category="receive")
            time.sleep(60)
        except BuffRequestBlocked as e:
            log(f"receive_worker: Buff 请求策略已阻止后台查询: {e}", "warn", category="receive")
            time.sleep(60)
        except Exception as e:
            log(f"receive_worker 异常 {type(e).__name__}: {e}", "error", category="receive")
            _worker_alert("receive_worker", e)
            time.sleep(60)

def _sync_market_sales(pipeline_cfg: dict) -> None:
    from app.steam_listings import fetch_my_listings, fetch_my_history_sold
    from app.sync_sold import apply_history_sale

    listed = set()
    pending = set()
    for purchase in get_purchases():
        aid = str(purchase.get("assetid") or "").strip()
        if not aid or positive_price(purchase.get("sale_price")) is not None:
            continue
        key = (purchase.get("_db_id"), aid)
        if purchase.get("listing_status") == SOLD_PENDING_PRICE:
            pending.add(key)
        elif purchase.get("listing"):
            listed.add(key)
    if not listed and not pending:
        return

    cookies = get_steam_credentials().get("cookies") or ""
    if not cookies:
        return
    debug = pipeline_cfg.get("steam_listings_debug") or pipeline_cfg.get("verbose_debug")
    debug_fn = (lambda message: log(message, "debug", category="steam")) if debug else None
    missing = set()
    if listed:
        ok, active_ids, err, _ = fetch_my_listings(cookies, debug_fn=debug_fn)
        if ok:
            missing = {key for key in listed if key[1] not in active_ids}
        else:
            log(f"[listing_check] 在售列表读取失败，保留原记录: {err}", "warn", category="steam")
    if not missing and not pending:
        return

    confirmed = set()
    ok, prices, err = fetch_my_history_sold(
        cookies, debug_fn=debug_fn, sold_assetids_out=confirmed,
    )
    if not ok:
        log(f"[listing_check] 成交历史读取失败，保留原记录: {err}", "warn", category="steam")
        return
    confirmed.update(prices)

    # Re-read after the network requests so a manual sale or delisting wins.
    new_sales = 0
    new_priced_sales = 0
    sold_at = time.time()
    for idx, purchase in enumerate(get_purchases()):
        aid = str(purchase.get("assetid") or "").strip()
        db_id = purchase.get("_db_id")
        key = (db_id, aid)
        was_pending = purchase.get("listing_status") == SOLD_PENDING_PRICE
        if was_pending:
            if key not in pending or positive_price(prices.get(aid)) is None:
                continue
        elif key not in missing or not purchase.get("listing"):
            continue
        if positive_price(purchase.get("sale_price")) is not None:
            continue

        if aid in confirmed:
            fields = apply_history_sale(purchase, prices.get(aid), sold_at)
            if not fields:
                continue
        else:
            fields = {"listing": False, "listing_status": "error"}

        updated = update_purchase_by_id(db_id, fields) if db_id else update_purchase(idx, fields)
        if not updated or was_pending or aid not in confirmed:
            continue
        new_sales += 1
        if fields.get("sale_price") is not None:
            new_priced_sales += 1

    # A later price correction must not trigger a second inventory refresh or sale.
    if not new_sales:
        return
    log(
        f"[listing_check] Steam 历史确认售出 {new_sales} 件，"
        f"其中成功回读价格 {new_priced_sales} 件；刷新库存",
        "info", category="steam",
    )
    ok, items, err = scan_cs2_inventory()
    if not ok:
        log(f"[listing_check] 售出后刷新库存失败: {err}", "warn", category="steam")
        return
    set_inventory(items)
    if new_priced_sales:
        from app.sell_pipeline import run_sell_phase_on_inventory_update
        run_sell_phase_on_inventory_update(items)


def listing_check_worker() -> None:
    while True:
        try:
            pipeline_cfg = load_app_config_validated().get("pipeline") or {}
            interval = max(60, int(pipeline_cfg.get("listing_check_interval_seconds", 600) or 600))
            time.sleep(interval)
            if is_steam_background_allowed():
                _sync_market_sales(pipeline_cfg)
        except Exception as e:
            log(f"listing_check_worker 异常 {type(e).__name__}: {e}", "error", category="steam")
            _worker_alert("listing_check_worker", e)
            time.sleep(60)


def _detect_account_currency_from_history() -> Optional[str]:
    """Derive the account currency from the newest priced market history event."""
    try:
        from app.steam_listings import (
            _currency_code_from_id,
            _fetch_history_page,
            _wallet_currency_id,
        )
        cred = get_steam_credentials()
        cookies_str = cred.get("cookies") or ""
        if not cookies_str:
            return None
        cookies_dict = {}
        for part in cookies_str.split(";"):
            s = part.strip()
            if "=" in s:
                k, _, v = s.partition("=")
                cookies_dict[k.strip()] = v.strip()
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/116.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "X-Requested-With": "XMLHttpRequest",
            "x-valve-request-type": "queryAction",
        }
        data, _err = _fetch_history_page(cookies_dict, headers, 0, 100, None)
        if data is None:
            return None
        from app.steam_listings import _find_history_node, _history_rows

        node = _find_history_node(data)
        if node is None:
            return None
        for raw in _history_rows(node):
            if not isinstance(raw, dict):
                continue
            purchase = raw.get("purchase")
            if not isinstance(purchase, dict):
                continue
            for key in ("received_currencyid", "currencyid"):
                currency_id = _wallet_currency_id(purchase.get(key))
                if currency_id is None:
                    continue
                code = _currency_code_from_id(currency_id)
                if code:
                    return code
        return None
    except Exception:
        return None
def _sync_account_profile_and_region(acc: dict) -> None:
    from app.services.steam_auth import fetch_steam_profile_via_api
    account_id = acc.get("id")
    cred = get_steam_credentials()
    cred_steam_id = (cred.get("steam_id") or "").strip()
    acc_steam_id = (acc.get("steam_id") or "").strip()
    cookies_str = cred.get("cookies") or ""
    if cred_steam_id and not acc_steam_id:
        update_account(account_id, steam_id=cred_steam_id)
        acc_steam_id = cred_steam_id
        log(f"account_sync: 从 credentials 同步 steam_id={cred_steam_id}", "info", category="account")
    steam_id = acc_steam_id or cred_steam_id
    if steam_id and cookies_str and (not acc.get("display_name") or not acc.get("avatar_url")):
        display_name, avatar_url = fetch_steam_profile_via_api(steam_id, cookies_str)
        if display_name or avatar_url:
            updates = {}
            if display_name and not acc.get("display_name"):
                updates["display_name"] = display_name
            if avatar_url and not acc.get("avatar_url"):
                updates["avatar_url"] = avatar_url
            if updates:
                update_account(account_id, **updates)
                log(f"account_sync: 已获取 Steam 资料 name={display_name or '(无)'} avatar={'(有)' if avatar_url else '(无)'}", "info", category="account")
        else:
            log("account_sync: 未能获取 Steam 资料（网络异常或 Cookie 失效）", "debug", category="account")

def sync_account_region_worker() -> None:
    try:
        acc = get_current_account()
        if not acc:
            log("account_region: 无当前账号，跳过同步", "debug", category="account")
            return
        log(
            f"account_region: 开始同步 account_id={acc.get('id')} username={acc.get('username') or ''} steam_id={acc.get('steam_id') or ''}",
            "debug",
            category="account",
        )
        _sync_account_profile_and_region(acc)
        
        from app.services.account_region import refresh_account_region_currency
        result = refresh_account_region_currency(acc.get("id"), skip_unconfigured=True)
        if not result.get("ok"):
            if result.get("skipped"):
                log(
                    f"account_region: {result.get('error') or '尚未完成 Steam 登录配置'}",
                    "debug",
                    category="account",
                )
                return
            log(
                f"account_region: 同步失败，已暂停自动出售安全许可: {result.get('error') or '未知原因'}",
                "error",
                category="account",
            )
            return
        log(
            f"account_region: 同步完成 account_id={acc.get('id')} "
            f"币种={result.get('currency_code')} 派生地区={result.get('region_code')}",
            "debug",
            category="account",
        )
    except Exception as e:
        log(f"account_region: 同步异常 {str(e)[:120]}", "error", category="account")
        return
def _session_keepalive_enabled(cfg: dict) -> bool:
    return bool((cfg.get("system") or {}).get("buff_session_keepalive_enabled", False))


def _session_keepalive_is_safe() -> bool:
    """Never open an auth browser while a pipeline or checkout is active."""

    from app.pipeline import is_shutdown_pending
    from app.services.buff_checkout_guard import get_unresolved_checkout

    if is_shutdown_pending() or get_unresolved_checkout() is not None:
        return False
    status = get_status() or {}
    return (
        status.get("status") != "running"
        and status.get("step") != "CHECKOUT_PENDING"
        and status.get("step") not in _BUFF_RECONCILIATION_REQUIRED_STEPS
    )


def session_keepalive_worker() -> None:
    from app.services.buff_auth import try_buff_auto_relogin

    while True:
        try:
            cfg = load_app_config_validated()
            if not _session_keepalive_enabled(cfg):
                # Poll the opt-in switch without touching either remote service.
                time.sleep(60)
                continue

            sys_cfg = cfg.get("system") or {}
            interval_h = float(sys_cfg.get("session_keepalive_hours", 4.0))
            if interval_h <= 0:
                log(
                    "keepalive: 已开启但 system.session_keepalive_hours<=0，等待配置修正",
                    "debug",
                    category="keepalive",
                )
                time.sleep(60)
                continue

            # The first request waits the complete configured interval; startup
            # no longer forces a browser visit after five minutes.
            time.sleep(interval_h * 3600)

            cfg = load_app_config_validated()
            if not _session_keepalive_enabled(cfg):
                continue
            while not _session_keepalive_is_safe():
                log("keepalive: 流水线或结账正在进行，延后会话保活", "debug", category="keepalive")
                time.sleep(60)
                cfg = load_app_config_validated()
                if not _session_keepalive_enabled(cfg):
                    break
            if not _session_keepalive_enabled(cfg):
                continue

            # Re-check immediately before launching the browser to close the
            # race between the wait loop and a newly started pipeline.
            if not _session_keepalive_is_safe():
                continue
            log("keepalive: 开始本轮 Buff 后台会话保活...", "info", category="keepalive")
            buff_ok, _buff_status, buff_msg = try_buff_auto_relogin()
            if not buff_ok:
                log(f"keepalive: Buff 保活未完成: {buff_msg}", "warn", category="keepalive")
            else:
                log(f"keepalive: Buff 保活成功: {buff_msg}", "info", category="keepalive")
            log("keepalive: 本轮 Buff 后台会话保活已完成", "info", category="keepalive")
        except Exception as e:
            log(f"keepalive: worker 异常 {e}, 15 分钟后重试", "error", category="keepalive")
            time.sleep(900)
