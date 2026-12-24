"""The inventory read must report why it failed instead of a generic message."""

from types import SimpleNamespace

import pytest

from app import inventory_cs2
from steam import inventory as steam_inventory
from steam.inventory import SteamInventoryError, _fetch_full_context
from steam.request_policy import SteamMarketCooldownActive


def _session(response):
    return SimpleNamespace(get=lambda *_a, **_k: response)


def test_market_cooldown_is_reported_as_a_cooldown(monkeypatch):
    def raise_cooldown(*_a, **_k):
        raise SteamMarketCooldownActive(42)

    session = SimpleNamespace(get=raise_cooldown)

    with pytest.raises(SteamInventoryError) as caught:
        _fetch_full_context(session, "7656", 730, 2)

    assert "冷却" in str(caught.value)


@pytest.mark.parametrize("status", [400, 404])
def test_client_error_status_is_reported(monkeypatch, status):
    response = SimpleNamespace(status_code=status, text="", json=lambda: {})

    with pytest.raises(SteamInventoryError) as caught:
        _fetch_full_context(_session(response), "7656", 730, 2)

    assert f"HTTP {status}" in str(caught.value)


@pytest.mark.parametrize("status", [500, 502, 503])
def test_server_error_is_retried_then_reported(monkeypatch, status):
    monkeypatch.setattr("utils.delay.jittered_sleep", lambda *_a: None)
    calls = []

    def get(*_a, **_k):
        calls.append(1)
        return SimpleNamespace(status_code=status, text="", json=lambda: {})

    with pytest.raises(SteamInventoryError) as caught:
        _fetch_full_context(SimpleNamespace(get=get), "7656", 730, 2)

    assert len(calls) == 3
    assert f"HTTP {status}" in str(caught.value)


def test_transient_server_error_recovers(monkeypatch):
    monkeypatch.setattr("utils.delay.jittered_sleep", lambda *_a: None)
    responses = [
        SimpleNamespace(status_code=500, text="", json=lambda: {}),
        SimpleNamespace(
            status_code=200,
            text="{}",
            json=lambda: {
                "success": 1,
                "total_inventory_count": 1,
                "assets": [{"assetid": "1", "classid": "2", "contextid": "2"}],
                "descriptions": [{"classid": "2", "name": "item"}],
            },
        ),
    ]
    session = SimpleNamespace(get=lambda *_a, **_k: responses.pop(0))

    assets, descs = _fetch_full_context(session, "7656", 730, 2)

    assert [asset["assetid"] for asset in assets] == ["1"]
    assert [desc["classid"] for desc in descs] == ["2"]


def test_non_json_body_is_reported():
    def boom():
        raise ValueError("not json")

    response = SimpleNamespace(status_code=200, text="<html>ok</html>", json=boom)

    with pytest.raises(SteamInventoryError) as caught:
        _fetch_full_context(_session(response), "7656", 730, 2)

    assert "非 JSON" in str(caught.value)


def test_empty_inventory_is_a_valid_result(monkeypatch):
    monkeypatch.setattr(
        steam_inventory,
        "_fetch_full_context",
        lambda *_a, **_k: ([], []),
    )
    data = steam_inventory.fetch_cs2_inventory(object(), "7656")

    assert data == {"assets": [], "descriptions": [], "total_count": 0}


def test_scan_surfaces_the_underlying_reason(monkeypatch):
    monkeypatch.setattr(
        inventory_cs2,
        "get_steam",
        lambda: {"steam_id": "7656", "cookies": "sessionid=test"},
    )
    monkeypatch.setattr(inventory_cs2, "create_market_session", lambda *_a: object())

    def fail(*_a, **_k):
        raise SteamInventoryError("Steam 库存接口返回 HTTP 503（appid=730 context=2）")

    monkeypatch.setattr(inventory_cs2, "fetch_cs2_inventory", fail)

    ok, items, error = inventory_cs2.scan_cs2_inventory()

    assert ok is False
    assert items == []
    assert "HTTP 503" in error
