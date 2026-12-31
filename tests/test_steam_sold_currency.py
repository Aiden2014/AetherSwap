"""Sale readback from the post-2026-11 Steam market QueryMyHistory action."""
import json
from types import SimpleNamespace

import pytest

from app import steam_listings


STEAM_ID = "76561198000000000"
COOKIES = f"steamLoginSecure={STEAM_ID}%7C%7Ctest; sessionid=test"
RATES = {"USD": 7.0, "HKD": 0.9, "INR": 0.08, "UAH": 0.18, "JPY": 0.05}


def _sale(assetid="123", *, cents=1000, currencyid=2023, name="Test Item", event_type=3):
    # Every real event carries its own listingid / time_event; derive both
    # deterministically so distinct assets never collapse into one event key.
    fingerprint = sum(ord(ch) for ch in assetid)
    return {
        "event_type": event_type,
        "time_event": 1780982631 + fingerprint,
        "time_listing": 1780982000,
        "listing": {
            "listingid": f"5535255570675079{fingerprint:02d}",
            "asset": {"appid": 730, "contextid": "2", "id": assetid, "classid": "1", "instanceid": "0"},
        },
        "description": {"name": name, "market_hash_name": name},
        "purchase": {"received_amount": cents, "received_currencyid": currencyid},
    }


def _pages(monkeypatch, tmp_path, pages):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "exchange_rate.json").write_text(json.dumps({"rates": RATES}), encoding="utf-8")
    monkeypatch.setattr(steam_listings, "__file__", str(tmp_path / "app" / "steam_listings.py"))

    sent = []
    remaining = list(pages)

    def respond(url, params, headers, cookies, debug_fn):
        sent.append(params)
        data = remaining.pop(0) if remaining else {"eResult": 1, "rgItems": [], "cTotal": 0}
        return SimpleNamespace(status_code=200, text=json.dumps(data), json=lambda: data)

    monkeypatch.setattr(steam_listings, "_get_with_retry", respond)
    return sent


def _page(events, c_total=None, key="rgItems"):
    total = len(events) if c_total is None else c_total
    return {"eResult": 1, key: events, "cTotal": total}


def test_sale_price_is_converted_from_received_amount(monkeypatch, tmp_path):
    _pages(monkeypatch, tmp_path, [_page([_sale(cents=1000, currencyid=2023)])])

    ok, sold, err = steam_listings.fetch_my_history_sold(COOKIES)

    assert ok, err
    # 1000 minor units of CNY (id 23) = 10.00 CNY, grossed up by the 15% fees.
    assert sold == {"123": 11.5}


def test_foreign_sale_price_uses_the_event_currency(monkeypatch, tmp_path):
    _pages(monkeypatch, tmp_path, [_page([_sale(cents=1000, currencyid=2001)])])

    ok, sold, err = steam_listings.fetch_my_history_sold(COOKIES)

    assert ok, err
    assert sold == {"123": 80.5}


def test_zero_decimal_currency_is_not_divided(monkeypatch, tmp_path):
    _pages(monkeypatch, tmp_path, [_page([_sale(cents=1000, currencyid=2008)])])

    ok, sold, err = steam_listings.fetch_my_history_sold(COOKIES)

    assert ok, err
    assert sold == {"123": 57.5}


def test_purchase_and_listing_events_are_not_treated_as_sales(monkeypatch, tmp_path):
    _pages(
        monkeypatch,
        tmp_path,
        [_page([_sale(assetid="buy", event_type=4), _sale(assetid="listed", event_type=2)])],
    )

    ok, sold, err = steam_listings.fetch_my_history_sold(COOKIES)

    assert ok, err
    assert sold == {}


def test_missing_exchange_rate_keeps_the_sale_but_skips_the_price(monkeypatch, tmp_path):
    _pages(monkeypatch, tmp_path, [_page([_sale(cents=1000, currencyid=2013)])])

    sold_assetids = set()
    ok, sold, err = steam_listings.fetch_my_history_sold(
        COOKIES, sold_assetids_out=sold_assetids
    )

    assert ok, err
    assert sold == {}
    assert sold_assetids == {"123"}


def test_unknown_currency_id_is_not_booked_as_a_price(monkeypatch, tmp_path):
    _pages(monkeypatch, tmp_path, [_page([_sale(cents=1000, currencyid=2999)])])

    sold_assetids = set()
    ok, sold, err = steam_listings.fetch_my_history_sold(
        COOKIES, sold_assetids_out=sold_assetids
    )

    assert ok, err
    assert sold == {}
    assert sold_assetids == {"123"}


def test_history_pages_in_50_aligned_hundreds(monkeypatch, tmp_path):
    # cTotal counts all events, including rows that are not sales.
    other = [{"event_type": 2, "listingid": str(i)} for i in range(148)]
    sent = _pages(
        monkeypatch,
        tmp_path,
        [
            _page([_sale(assetid="a"), *other[:99]], c_total=150),
            _page([_sale(assetid="b"), *other[99:]], c_total=150),
        ],
    )

    ok, sold, err = steam_listings.fetch_my_history_sold(COOKIES)

    assert ok, err
    assert sold == {"a": 11.5, "b": 11.5}
    assert [json.loads(p["qp"]) for p in sent] == [[0, 100], [100, 100]]


def test_history_names_are_returned_for_repair(monkeypatch, tmp_path):
    _pages(monkeypatch, tmp_path, [_page([_sale(name="AK-47 | Redline")])])

    ok, sold, names, err = steam_listings.fetch_my_history_sales(COOKIES)

    assert ok, err
    assert names == {"123": "AK-47 | Redline"}


def test_repeated_history_page_cannot_complete_the_declared_total(monkeypatch, tmp_path):
    monkeypatch.setattr(steam_listings, "HISTORY_PAGE_SIZE", 1)
    repeated = _sale(assetid="a")
    sent = _pages(
        monkeypatch,
        tmp_path,
        [_page([repeated], c_total=2), _page([repeated], c_total=2)],
    )

    ok, sold, err = steam_listings.fetch_my_history_sold(COOKIES)

    assert not ok and err
    assert sold == {}
    assert len(sent) == 2


@pytest.mark.parametrize("second", [
    _page([], c_total=2),
    _page([None], c_total=2),
    _page([{"event_type": 3, "asset": {}}], c_total=2),
    {"data": 8},
    {"data": {"eResult": 8, "rgEvents": []}},
])
def test_history_failure_does_not_publish_partial_sales(monkeypatch, tmp_path, second):
    monkeypatch.setattr(steam_listings, "HISTORY_PAGE_SIZE", 1)
    _pages(monkeypatch, tmp_path, [_page([_sale()], c_total=2), second])
    confirmed = {"existing"}
    ok, sold, names, err = steam_listings.fetch_my_history_sales(
        COOKIES, sold_assetids_out=confirmed
    )
    assert not ok and err
    assert sold == names == {}
    assert confirmed == {"existing"}


@pytest.mark.parametrize("page", [
    _page([_sale()], c_total=2),
    {"rgEvents": [_sale()], "bMore": False, "cTotal": 101},
    {"data": {"cTotal": 1, "data": {"rgItems": []}}},
])
def test_history_rejects_truncated_pages(monkeypatch, tmp_path, page):
    _pages(monkeypatch, tmp_path, [page])
    ok, sold, err = steam_listings.fetch_my_history_sold(COOKIES)
    assert not ok and err and not sold


def test_history_distinguishes_events_without_listing_or_time(monkeypatch, tmp_path):
    events = [
        {"event_type": 2, "asset": {"id": "a"}},
        {"event_type": 3, "asset": {"id": "a"}},
        {"event_type": 3, "asset": {"assetid": "b"}, "purchase": _sale()["purchase"]},
    ]
    _pages(monkeypatch, tmp_path, [{"data": {"data": _page(events, key="rgEvents")}}])
    confirmed = {"existing"}
    ok, sold, err = steam_listings.fetch_my_history_sold(COOKIES, sold_assetids_out=confirmed)
    assert ok, err
    assert sold == {"b": 11.5}
    assert confirmed == {"existing", "a", "b"}


def test_history_page_limit_is_not_a_successful_end(monkeypatch, tmp_path):
    monkeypatch.setattr(steam_listings, "HISTORY_PAGE_SIZE", 1)
    monkeypatch.setattr(steam_listings, "HISTORY_MAX_PAGES", 1)
    _pages(monkeypatch, tmp_path, [_page([_sale()], c_total=2)])
    ok, sold, err = steam_listings.fetch_my_history_sold(COOKIES)
    assert not ok and err and not sold


def test_history_accepts_a_nested_action_payload(monkeypatch, tmp_path):
    nested = {"data": _page([_sale()])}
    _pages(monkeypatch, tmp_path, [nested])

    ok, sold, err = steam_listings.fetch_my_history_sold(COOKIES)

    assert ok, err
    assert sold == {"123": 11.5}


def test_history_still_accepts_the_legacy_rgevents_key(monkeypatch, tmp_path):
    _pages(monkeypatch, tmp_path, [_page([_sale()], key="rgEvents")])

    ok, sold, err = steam_listings.fetch_my_history_sold(COOKIES)

    assert ok, err
    assert sold == {"123": 11.5}


def test_history_refuses_rows_that_are_not_events(monkeypatch, tmp_path):
    # A listings row must never be booked as a sale.
    listing_row = {"listing": {"listingid": "1", "asset": {"id": "123"}}, "description": {}}
    _pages(monkeypatch, tmp_path, [_page([listing_row])])

    ok, sold, err = steam_listings.fetch_my_history_sold(COOKIES)

    assert ok is False
    assert sold == {}
    assert "不是历史事件" in err


@pytest.mark.parametrize("fields", [
    {}, {"event_type": None}, {"event_type": True}, {"event_type": 3.0},
    {"event_type": 0}, {"event_type": -1},
    {"event_type": ""}, {"event_type": "sold"}, {"event_type": []},
])
def test_purchase_without_valid_event_type_invalidates_snapshot(monkeypatch, tmp_path, fields):
    ambiguous = _sale(assetid="456")
    del ambiguous["event_type"]
    ambiguous.update(fields)
    _pages(monkeypatch, tmp_path, [_page([_sale(), ambiguous])])
    confirmed = {"existing"}
    ok, sold, names, err = steam_listings.fetch_my_history_sales(
        COOKIES, sold_assetids_out=confirmed
    )
    assert not ok and "event_type" in err
    assert sold == names == {}
    assert confirmed == {"existing"}


def test_history_accepts_decimal_event_type_strings(monkeypatch, tmp_path):
    history = [_sale("sale", event_type="3"), _sale("buy", event_type="4"), _sale("other", event_type=999)]
    _pages(monkeypatch, tmp_path, [_page(history, key="rgEvents")])
    assert steam_listings.fetch_my_history_sold(COOKIES) == (True, {"sale": 11.5}, "")


def test_missing_login_cookie_is_rejected_without_a_request(monkeypatch, tmp_path):
    def explode(*_args, **_kwargs):
        raise AssertionError("Steam must not be called without a login cookie")

    monkeypatch.setattr(steam_listings, "_get_with_retry", explode)

    assert steam_listings.fetch_my_history_sold("sessionid=test") == (False, {}, "未登录 Steam")


def test_unsuccessful_eresult_is_reported_as_a_failure(monkeypatch, tmp_path):
    _pages(monkeypatch, tmp_path, [{"eResult": 21, "rgItems": []}])

    ok, sold, err = steam_listings.fetch_my_history_sold(COOKIES)

    assert ok is False
    assert sold == {}
    assert "eResult=21" in err
