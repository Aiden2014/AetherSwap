import base64
import json
import math
import time
from typing import Optional
from urllib.parse import unquote, urlparse
import requests
import urllib3
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

try:
    from curl_cffi import requests as curl_requests
except ImportError:  # pragma: no cover - dependency is declared in requirements
    curl_requests = None

MARKET_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/116.0.5845.97 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
    "X-Requested-With": "XMLHttpRequest",
}


class _MarketReadAdapter(requests.adapters.HTTPAdapter):
    """Use curl_cffi Chrome impersonation for Steam market/inventory traffic.

    Steam's rebuilt market answers HTTP 429 to plain requests clients, so both
    the market query actions (GET) and the market mutation actions (POST) have
    to go through a browser-impersonating transport.
    """

    _READ_PREFIXES = (
        "/market/listings/", "/market/pricehistory/", "/market/itemordershistogram",
        "/market/orderbook", "/market/mylistings/", "/market/myhistory/", "/market/actions",
        "/inventory/",
    )
    _WRITE_PATHS = ("/market/actions",)

    @classmethod
    def _is_market_read(cls, request) -> bool:
        parsed = urlparse(request.url)
        path = parsed.path
        return (
            request.method == "GET"
            and parsed.hostname == "steamcommunity.com"
            and (path in ("/market", "/market/") or path.startswith(cls._READ_PREFIXES))
        )

    @classmethod
    def _is_market_write(cls, request) -> bool:
        parsed = urlparse(request.url)
        return (
            request.method == "POST"
            and parsed.hostname == "steamcommunity.com"
            and parsed.path.rstrip("/") in cls._WRITE_PATHS
        )

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        is_read = self._is_market_read(request)
        is_write = self._is_market_write(request)
        if (not is_read and not is_write) or curl_requests is None:
            return super().send(
                request, stream=stream, timeout=timeout, verify=verify,
                cert=cert, proxies=proxies,
            )

        headers = {
            name: value for name, value in request.headers.items()
            if name.lower() not in {"host", "connection", "content-length", "accept-encoding"}
        }
        try:
            if is_write:
                raw = curl_requests.post(
                    request.url,
                    headers=headers,
                    data=request.body,
                    proxies=proxies,
                    timeout=timeout,
                    verify=verify,
                    impersonate="chrome120",
                )
            else:
                raw = curl_requests.get(
                    request.url,
                    headers=headers,
                    proxies=proxies,
                    timeout=timeout,
                    verify=verify,
                    impersonate="chrome120",
                )
        except Exception as exc:
            if isinstance(exc, requests.RequestException):
                raise
            raise requests.ConnectionError(str(exc)) from exc

        response = requests.Response()
        response.status_code = raw.status_code
        response.url = raw.url
        response.headers.update(raw.headers)
        response.encoding = raw.encoding
        response._content = raw.content
        response._content_consumed = True
        response.request = request
        response.steam_transport = "curl_cffi"
        return response


class _SteamSession(requests.Session):
    """Apply the app's proxy policy to callers without their own routing loop."""

    def __init__(self, *, allow_auth_during_cooldown=False):
        super().__init__()
        self._allow_auth_during_cooldown = allow_auth_during_cooldown

    def request(self, method, url, **kwargs):
        parsed = urlparse(url)
        is_auth_check = (
            self._allow_auth_during_cooldown
            and method.upper() == "GET"
            and parsed.path.rstrip("/") == "/my/profile"
        )
        if parsed.hostname == "steamcommunity.com" and not is_auth_check:
            from steam.request_policy import check_steam_market_cooldown

            check_steam_market_cooldown()
        # Market order-book callers already select proxies and own their retries.
        if "proxies" in kwargs:
            return super().request(method, url, **kwargs)

        from utils.proxy_manager import get_proxy_manager

        manager = get_proxy_manager()
        proxies = manager.get_proxies_for_request()
        if manager.should_always_use_proxy() and not proxies:
            raise requests.exceptions.ProxyError("Steam 代理已启用，但没有可用节点")
        if proxies:
            # Pass per request so environment proxies cannot override this choice.
            kwargs["proxies"] = dict(proxies)
        try:
            return super().request(method, url, **kwargs)
        except (requests.ConnectionError, requests.Timeout):
            # A failed write may have reached Steam. Never replay it implicitly.
            if method.upper() not in ("GET", "HEAD") or not manager.should_use_proxy_on_failure():
                raise
            fallback = manager.get_proxies_for_request(failed=True)
            if not fallback or fallback == proxies:
                raise
            kwargs["proxies"] = dict(fallback)
            return super().request(method, url, **kwargs)


def create_steam_session(*, verify: bool = False, allow_auth_during_cooldown: bool = False) -> requests.Session:
    session = _SteamSession(allow_auth_during_cooldown=allow_auth_during_cooldown)
    session.verify = verify
    session.mount("https://steamcommunity.com/market", _MarketReadAdapter())
    session.mount("https://steamcommunity.com/inventory/", _MarketReadAdapter())
    return session


def get_market(url, *, headers=None, cookies=None, proxies=None, timeout=15, verify=False):
    with create_steam_session(verify=verify) as session:
        if cookies:
            session.cookies.update(cookies)
        kwargs = {"headers": headers, "timeout": timeout}
        if proxies is not None:
            kwargs["proxies"] = proxies
        return session.get(url, **kwargs)


def post_market(url, *, json_body=None, headers=None, cookies=None, proxies=None, timeout=15, verify=False):
    """POST a Steam market mutation through the browser-impersonating session.

    Never retried: a failed write may already have reached Steam.
    """
    with create_steam_session(verify=verify) as session:
        if cookies:
            session.cookies.update(cookies)
        kwargs = {"headers": headers, "timeout": timeout}
        if proxies is not None:
            kwargs["proxies"] = proxies
        if json_body is not None:
            kwargs["data"] = json.dumps(json_body, ensure_ascii=False, separators=(",", ":"))
        return session.post(url, **kwargs)


def parse_cookies(cookie_str: str) -> dict:
    out = {}
    for item in cookie_str.split(";"):
        s = item.strip()
        if "=" in s:
            k, _, v = s.partition("=")
            out[k.strip()] = v.strip()
    return out
def steam_login_cookie_expired(cookie_str: str) -> bool:
    """Reject locally expired JWTs; unverified claims never establish validity."""
    secure = parse_cookies(cookie_str or "").get("steamLoginSecure", "")
    token = unquote(secure).partition("||")[2]
    parts = token.split(".")
    if len(parts) != 3:
        return False
    try:
        payload = base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))
        claims = json.loads(payload)
        expiry = claims.get("exp") if isinstance(claims, dict) else None
        return (
            type(expiry) in (int, float)
            and math.isfinite(expiry)
            and expiry <= time.time()
        )
    except (ValueError, TypeError, OverflowError):
        return False


def create_market_session(
    cookies_raw: str,
    steam_id: str,
    *,
    headers: Optional[dict] = None,
    verify: bool = False,
) -> requests.Session:
    session = create_steam_session(verify=verify)
    session.cookies.update(parse_cookies(cookies_raw))
    h = {**MARKET_HEADERS, "Referer": f"https://steamcommunity.com/profiles/{steam_id}/inventory/"}
    if headers:
        h.update(headers)
    session.headers.update(h)
    return session
