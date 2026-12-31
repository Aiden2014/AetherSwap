"""Offline checks for complete active-listing snapshots."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import steam_listings


COOKIES = {"steamLoginSecure": "test"}
LEGACY_HTML = (
    'var g_rgListingInfo = {"1":{"asset":{"id":"99"}}};'
    'var g_rgInventory = {"730":{"2":{"99":{"market_hash_name":"Old"}}}};'
)


def _response(payload=None, *, status=200, html=""):
    return SimpleNamespace(status_code=status, text=html or json.dumps(payload), json=lambda: payload)


def _respond(monkeypatch, *responses):
    request = Mock(side_effect=responses)
    monkeypatch.setattr(steam_listings, "_get_with_retry", request)
    return request


def _item(number):
    return {
        "listing": {"listingid": str(1000 + number), "asset": {"id": number}},
        "description": {"market_hash_name": f"Item {number}"},
    }


@pytest.mark.parametrize("payload", [
    {"data": {"eResult": 1, "cTotal": 0, "rgItems": []}},
    {"cTotalListings": "0", "rgListings": {}},
    {"rgItems": [], "bMore": False},
])
def test_explicit_empty_list_is_success(monkeypatch, payload):
    request = _respond(monkeypatch, _response(payload))
    assert steam_listings.fetch_my_listings(COOKIES) == (True, set(), "", {})
    assert request.call_count == 1


def test_fixed_offsets_and_legacy_fields(monkeypatch):
    request = _respond(
        monkeypatch,
        _response({"data": {"rgItems": [_item(i) for i in range(1, 51)], "cTotal": 52}}),
        _response({"rgListings": {
            "1051": {"asset": {"assetid": "51", "market_name": "Other"}},
            "1052": {"asset_id": "52"},
        }, "cTotalListings": "52", "bMore": False}),
    )
    ok, ids, error, names = steam_listings.fetch_my_listings(COOKIES)
    assert ok, error
    assert ids == {str(i) for i in range(1, 53)}
    assert names["1"] == "Item 1"
    assert names["51"] == "Other"
    assert "52" not in names
    for start, call in zip([0, 50], request.call_args_list, strict=True):
        url, params, headers = call.args[:3]
        assert url == steam_listings.MARKET_ACTIONS_URL
        assert params["q"] == "QueryMyListings"
        assert json.loads(params["qp"]) == [start, 50, {"bGetAllData": True, "category": "active"}]
        assert headers["x-valve-request-type"] == "queryAction"


@pytest.mark.parametrize("payload", [
    {"data": 8},
    {"data": 8, "rgItems": [], "cTotal": 0},
    {"cTotal": 2, "data": {"cTotal": 0, "rgItems": []}},
    {"eResult": 8, "data": {"rgItems": [], "cTotal": 0}},
    {"data": {"eResult": 8, "rgItems": []}},
    {},
    {"eResult": 1, "cTotal": 0},
    {"cTotal": 1, "rgItems": None},
    {"cTotal": 0, "rgItems": "[]"},
    {"cTotal": "invalid", "rgItems": []},
    {"cTotal": -1, "rgItems": []},
    {"cTotal": 1, "rgItems": []},
    {"cTotal": 0, "rgItems": [_item(1)]},
    {"cTotal": 2, "rgItems": [_item(1)], "bMore": False},
    {"cTotal": 2, "rgItems": [_item(1)]},
    {"cTotal": 1, "rgItems": [_item(1)], "bMore": True},
    {"rgItems": [], "bMore": True},
    {"cTotal": 2, "rgItems": [_item(1), None]},
    {"cTotal": 2, "rgItems": [_item(1), {"listing": {"asset": {"id": " "}}}]},
    {"cTotal": 2, "rgListings": {"a": _item(1), "b": {}}},
    {"cTotal": 2, "rgItems": [_item(1), {"asset": {"id": ["2"]}}]},
    {"cTotal": 2, "rgItems": [_item(1), {"assetid": True}]},
    {"cTotal": 2, "rgItems": [_item(1), {"listingid": "1001", "assetid": "2"}]},
    {"cTotal": 2, "rgItems": [_item(1), {"assetid": "1"}]},
])
def test_invalid_action_cannot_be_rescued_by_legacy_html(monkeypatch, payload):
    request = _respond(monkeypatch, _response(payload), _response(html=LEGACY_HTML))
    ok, ids, error, names = steam_listings.fetch_my_listings(COOKIES)
    assert not ok and error
    assert ids == set() and names == {}
    assert request.call_count == 1


@pytest.mark.parametrize("second", [
    _response({"rgItems": [], "cTotal": 2}),
    _response({"rgItems": [_item(1)], "cTotal": 2}),
    _response({"rgItems": [_item(2)], "cTotal": 1}),
    _response({"rgItems": [{}], "cTotal": 2}),
    _response(status=404),
])
def test_bad_later_page_discards_everything(monkeypatch, second):
    monkeypatch.setattr(steam_listings, "MYLISTINGS_PAGE_SIZE", 1)
    first = _response({"rgItems": [_item(1)], "cTotal": 2})
    request = _respond(monkeypatch, first, second, _response(html=LEGACY_HTML))
    ok, ids, error, names = steam_listings.fetch_my_listings(COOKIES)
    assert not ok and error
    assert ids == set() and names == {}
    assert request.call_count == 2


def test_page_limit_with_more_outstanding_fails(monkeypatch):
    monkeypatch.setattr(steam_listings, "MYLISTINGS_PAGE_SIZE", 1)
    monkeypatch.setattr(steam_listings, "MYLISTINGS_MAX_PAGES", 1)
    _respond(monkeypatch, _response({"rgItems": [_item(1)], "bMore": True}))
    ok, ids, error, names = steam_listings.fetch_my_listings(COOKIES)
    assert not ok and error and not ids and not names


def test_more_without_total_requires_a_nonempty_next_page(monkeypatch):
    monkeypatch.setattr(steam_listings, "MYLISTINGS_PAGE_SIZE", 1)
    first = _response({"rgItems": [_item(1)], "bMore": True})
    _respond(monkeypatch, first, _response({"rgItems": [], "bMore": False}))
    ok, ids, error, names = steam_listings.fetch_my_listings(COOKIES)
    assert not ok and error and not ids and not names

    _respond(monkeypatch, first, _response({"rgItems": [{"assetid": 2}], "bMore": False}))
    assert steam_listings.fetch_my_listings(COOKIES) == (True, {"1", "2"}, "", {"1": "Item 1"})


def test_full_page_without_paging_metadata_allows_empty_end_marker(monkeypatch):
    monkeypatch.setattr(steam_listings, "MYLISTINGS_PAGE_SIZE", 1)
    _respond(monkeypatch, _response({"rgItems": [_item(1)]}), _response({"rgItems": []}))
    assert steam_listings.fetch_my_listings(COOKIES) == (True, {"1"}, "", {"1": "Item 1"})


def test_missing_action_still_supports_legacy_html(monkeypatch):
    _respond(monkeypatch, _response(status=404), _response(html=LEGACY_HTML))
    assert steam_listings.fetch_my_listings(COOKIES) == (True, {"99"}, "", {"99": "Old"})


def test_legacy_html_cannot_skip_a_broken_listing(monkeypatch):
    html = LEGACY_HTML.replace('{"1":', '{"2":{}, "1":')
    _respond(monkeypatch, _response(status=404), _response(html=html))
    ok, ids, error, names = steam_listings.fetch_my_listings(COOKIES)
    assert not ok and error and not ids and not names


def test_legacy_json_accepts_the_asset_map_key(monkeypatch):
    data = {"success": 1, "assets": {"730": {"2": {"123": {"name": "Item"}}}}}
    _respond(monkeypatch, _response(status=404), _response(html="<html/>"), _response(data))
    assert steam_listings.fetch_my_listings(COOKIES) == (True, {"123"}, "", {"123": "Item"})


@pytest.mark.parametrize("data", [
    {"success": True},
    {"success": True, "assets": {"730": {"2": {"1": {}, "2": None}}}},
    {"success": True, "assets": {"730": {"2": {"1": {}}}}, "total_count": 2},
])
def test_legacy_json_requires_complete_assets(monkeypatch, data):
    _respond(monkeypatch, _response(status=404), _response(html="<html/>"), _response(data))
    ok, ids, error, names = steam_listings.fetch_my_listings(COOKIES)
    assert not ok and error and not ids and not names
