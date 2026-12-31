"""Wallet resolution and transaction guards with simulated Steam responses."""
import json
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest
import requests

from app import gift_engine
from app.routes import gift
from app.services import account_region
from steam import request_policy
from utils import proxy_manager

COOKIES = "steamLoginSecure=222%7C%7Ctest"
MARKET = "/market/"
CART = "/cart/"
API = "/IWalletService/GetWalletDetails/v1"
STORE = "/api/getfundwalletinfo"
ORDERBOOK = "/market/orderbook"


def response(body="", status=200):
    reply = requests.Response()
    reply.status_code = status
    reply.encoding = "utf-8"
    reply._content = (body if isinstance(body, str) else json.dumps(body)).encode()
    return reply


def ssr_page(wallet, *, encoded=False):
    queries = {"queries": [
        {"queryKey": ["Other"], "state": {"data": {"has_wallet": True, "currency": 13}}},
        {"queryKey": ["CurrentUserWalletDetails"], "state": {"data": wallet}},
    ]}
    if encoded:
        context = json.dumps({"queryData": json.dumps(queries)})
        return f"window.SSR.renderContext=JSON.parse({json.dumps(context)});"
    return '<script id="valve-ssr-data">' + json.dumps({"renderContext": {"queryData": queries}}) + "</script>"


@pytest.fixture
def steam(monkeypatch):
    cooldown = request_policy.MarketCooldown(lambda: 1000)
    monkeypatch.setattr(request_policy, "steam_market_cooldown", cooldown)
    monkeypatch.setattr(gift_engine, "steam_market_cooldown", cooldown)
    monkeypatch.setattr(proxy_manager, "get_proxy_manager", lambda: SimpleNamespace(
        get_proxies_for_request=lambda: None,
    ))
    replies = {
        MARKET: response(),
        CART: response("""<div data-store_user_config='{"webapi_token":"test"}'></div>"""),
        API: response({"response": {}}),
        STORE: response({"success": 0}),
        ORDERBOOK: response({"data": {"success": True, "data": {"eCurrency": 13}}}),
    }
    calls = []

    def get(url, **kwargs):
        path = urlsplit(url).path
        calls.append(path)
        return replies[path]

    monkeypatch.setattr(gift_engine.requests, "get", get)
    monkeypatch.setattr(gift_engine, "get_market", get)
    return SimpleNamespace(replies=replies, calls=calls, cooldown=cooldown)


@pytest.mark.parametrize("encoded", [False, True])
def test_open_wallet_ssr_takes_priority_over_guest_orderbook(steam, encoded):
    steam.replies[MARKET] = response(ssr_page({
        "currency": "23", "has_wallet": True, "balance": "409", "delayed_balance": "20",
        "user_country_code": "IN", "wallet_country_code": "cn",
    }, encoded=encoded))

    wallet = gift_engine.get_wallet_balance(COOKIES)

    assert steam.calls == [MARKET]
    assert wallet["wallet_country"] == wallet["country_code"] == "CN"
    assert wallet["currency_code"] == "CNY" and wallet["currency_verified"] is True
    assert wallet["balance_raw"] == 429 and wallet["balance_display"] == "¥4.29"
    assert wallet["balance_known"] is True and wallet["wallet_available"] is True


@pytest.mark.parametrize("key_first", [False, True])
def test_escaped_fragment_and_no_divide_currency(steam, key_first):
    wallet = {"wallet_currency": 8, "has_wallet": True, "wallet_balance": "1234"}
    query = {"state": {"data": wallet}, "queryHash": '["CurrentUserWalletDetails"]',
             "queryKey": ["CurrentUserWalletDetails"]}
    if key_first:
        query = dict(reversed(query.items()))
    fragment = json.dumps(query)[1:-1]
    steam.replies[MARKET] = response("prefix " + json.dumps(json.dumps(fragment)) + " suffix")
    assert gift_engine.get_wallet_balance(COOKIES)["balance_display"] == "¥1,234"
    assert steam.calls == [MARKET]


@pytest.mark.parametrize("escaped", [False, True])
def test_unrelated_query_never_supplies_wallet_data(steam, escaped):
    wallet = {"has_wallet": True, "currency": 1, "balance": 123}
    fragments = [
        {"state": {"data": wallet}, "queryKey": ["Other"]},
        {"queryKey": ["CurrentUserWalletDetails"], "state": {"data": None}},
        {"state": {"data": wallet}, "queryKey": ["NotCurrentUserWalletDetails"]},
    ]
    page = json.dumps(fragments)
    steam.replies[MARKET] = response(json.dumps(page) if escaped else page)
    result = gift_engine.get_wallet_balance(COOKIES)
    assert result["currency_verified"] is False and result["balance_raw"] is None


def test_nearby_key_and_detached_state_cannot_verify_currency():
    state = json.dumps({"state": {"data": {"has_wallet": True, "currency": 23}}})
    key = json.dumps({"queryKey": ["CurrentUserWalletDetails"]})
    assert gift_engine._parse_market_ssr_wallet(state + "," + key) == {}
    assert gift_engine._parse_market_ssr_wallet(key + "," + state) == {}
    assert gift_engine._parse_market_ssr_wallet('{"has_wallet":true,"currency":23}' + key) == {}


def test_empty_legacy_currency_hint_does_not_override_open_ssr_wallet(steam):
    hint = 'var g_rgWalletInfo = {"wallet_currency":1};'
    steam.replies[MARKET] = response(hint + ssr_page({
        "has_wallet": True, "wallet_currency_id": 23, "currency_code": "CNY", "balance": 0,
    }))
    assert gift_engine.get_wallet_balance(COOKIES)["currency_code"] == "CNY"


def test_conflicting_wallet_fields_do_not_fall_through_to_guest_orderbook(steam):
    steam.replies[MARKET] = response(ssr_page({
        "has_wallet": True, "currency": 1, "currency_code": "CNY",
    }))
    with pytest.raises(RuntimeError, match="币种字段不一致"):
        gift_engine.get_wallet_balance(COOKIES)
    assert steam.calls == [MARKET]


def test_unopened_cn_wallet_is_display_only(steam):
    steam.replies[MARKET] = response(ssr_page({
        "has_wallet": False, "user_country_code": "cn", "has_wallet_in_other_regions": False,
    }))
    wallet = gift_engine.get_wallet_balance(COOKIES)
    assert wallet["currency_code"] == "CNY" and wallet["currency_verified"] is False
    assert wallet["wallet_available"] is False
    assert wallet["balance_raw"] == 0 and wallet["balance_display"] == "¥0.00"
    assert steam.calls == [MARKET]


@pytest.mark.parametrize("country,other_regions", [("CN", True), ("IN", False)])
def test_unopened_wallet_never_uses_guest_currency(steam, country, other_regions):
    steam.replies[MARKET] = response(ssr_page({
        "has_wallet": False, "user_country_code": country, "has_wallet_in_other_regions": other_regions,
    }))
    with pytest.raises(RuntimeError, match="尚未开通"):
        gift_engine.get_wallet_balance(COOKIES)
    assert ORDERBOOK not in steam.calls


@pytest.mark.parametrize("amount,expected", [(None, None), ("", None), ("invalid", None), ("0", 0), ("325", 325)])
def test_store_user_wallet_currency_and_partial_balance(steam, amount, expected):
    wallet = {"currency": "CNY"}
    if amount is not None:
        wallet["amount"] = amount
    steam.replies[STORE] = response({"success": 1, "steamid": "222", "country_code": "cn", "user_wallet": wallet})
    result = gift_engine.get_wallet_balance(COOKIES)
    assert result["currency_code"] == "CNY" and result["currency_verified"] is True
    assert result["balance_raw"] == expected
    assert result["balance_known"] == (expected is not None)
    assert ORDERBOOK not in steam.calls


@pytest.mark.parametrize("identity", [
    {}, {"logged_in": False}, {"steamid": "0"}, {"steamid": "333", "logged_in": True},
    {"steamid": "222", "is_logged_in": False}, {"accountid": 0, "logged_in": True},
])
def test_anonymous_or_mismatched_store_wallet_is_not_login_evidence(steam, account, identity):
    steam.replies[STORE] = response({
        "success": 1, "country_code": "US", "user_wallet": {"currency": 1, "amount": 0}, **identity,
    })
    wallet = gift.api_gift_balance()
    assert wallet["currency_verified"] is False
    assert wallet["balance_raw"] is None and wallet["balance_known"] is False
    account.update.assert_not_called()
    assert gift.api_gift_send(account.body)["ok"] is False
    account.thread.assert_not_called()


@pytest.mark.parametrize("store", [
    response(status=503), response("bad json"),
    response({"success": 1, "user_wallet": {"amount": 1234}, "country_code": "CN"}),
])
def test_guest_orderbook_cannot_supply_account_currency_or_label_amount(steam, store):
    steam.replies[STORE] = store
    result = gift_engine.get_wallet_balance(COOKIES)
    assert result["currency_code"] == "SGD" and result["currency_verified"] is False
    assert result["balance_raw"] is None and result["balance_known"] is False
    assert result["balance_display"] == "余额未知"
    assert steam.calls[-1] == ORDERBOOK


@pytest.mark.parametrize("path,body", [
    (MARKET, ssr_page({"has_wallet": True, "currency": 999})),
    (API, {"response": {"currency": 999, "balance": 0}}),
    (STORE, {"success": 1, "logged_in": True, "user_wallet": {"currency": 999}}),
    (ORDERBOOK, {"eCurrency": 999}),
])
def test_unknown_currency_is_terminal(steam, path, body):
    steam.replies[path] = response(body)
    with pytest.raises(RuntimeError, match="未知 Steam 钱包币种 ID: 999"):
        gift_engine.get_wallet_balance(COOKIES)
    assert steam.calls[-1] == path


@pytest.mark.parametrize("path", [MARKET, CART, API, STORE, ORDERBOOK])
def test_429_stops_fallback_and_defers_next_request(steam, path):
    limited = response(status=429)
    limited.headers["Retry-After"] = "91"
    steam.replies[path] = limited
    for _ in range(2):
        with pytest.raises(request_policy.SteamMarketCooldownActive):
            gift_engine.get_wallet_balance(COOKIES)
    assert steam.cooldown.remaining() == 91
    assert steam.calls == [MARKET, CART, API, STORE, ORDERBOOK][:steam.calls.index(path) + 1]


@pytest.fixture
def account(monkeypatch):
    user = {"id": "a", "steam_id": "222", "currency_code": "CNY"}
    update = Mock()
    monkeypatch.setattr(account_region, "get_account", lambda aid: user)
    monkeypatch.setattr(gift, "get_current_account", lambda: user)
    for module in (account_region, gift):
        monkeypatch.setattr(module, "get_steam_credentials", lambda: {"cookies": COOKIES})
        monkeypatch.setattr(module, "update_account", update)
    thread = Mock()
    monkeypatch.setattr(gift, "threading", SimpleNamespace(Thread=thread))
    monkeypatch.setattr(gift, "_gift_tasks", {})
    body = gift.GiftBody(friend_steamid="123", item_id="12", item_type="subid")
    return SimpleNamespace(update=update, thread=thread, body=body)


@pytest.mark.parametrize("unopened", [True, False])
def test_unverified_currency_cannot_update_account_or_start_transaction(steam, account, unopened):
    if unopened:
        steam.replies[MARKET] = response(ssr_page({"has_wallet": False, "user_country_code": "CN"}))
    result = gift.api_gift_balance()
    assert result["ok"] and result["currency_verified"] is False
    account.update.assert_not_called()
    assert gift.api_gift_send(account.body)["ok"] is False
    account.thread.assert_not_called()
    assert account_region.refresh_account_region_currency("a")["ok"] is False
    account.update.assert_called_once()
    changes = account.update.call_args.kwargs
    assert changes["region_check_ok"] is False
    assert not {"currency_code", "wallet_currency_id", "currency_checked_at", "region_code"} & changes.keys()


def test_verified_currency_with_unknown_balance_permits_gift_task(steam, account):
    steam.replies[MARKET] = response(ssr_page({"has_wallet": True, "currency": 23}))
    result = gift.api_gift_balance()
    assert result["ok"] and result["balance_known"] is False and result["balance_raw"] is None
    assert account.update.call_args.kwargs["currency_code"] == "CNY"
    assert gift.api_gift_send(account.body)["ok"] is True
    account.thread.return_value.start.assert_called_once()
    assert steam.calls == [MARKET, MARKET]


@pytest.mark.parametrize("send", [False, True])
def test_account_switch_during_wallet_read_blocks_write_and_gift(monkeypatch, account, send):
    current = {"id": "a", "steam_id": "222"}
    monkeypatch.setattr(gift, "get_current_account", lambda: current)

    def switch_account(cookies):
        current.update(id="b", steam_id="333")
        return {"currency_id": 23, "currency_code": "CNY", "currency_verified": True}

    monkeypatch.setattr(gift_engine, "get_wallet_balance", switch_account)
    result = gift.api_gift_send(account.body) if send else gift.api_gift_balance()
    assert result["ok"] is False and "已切换" in result["error"]
    account.update.assert_not_called()
    account.thread.assert_not_called()
