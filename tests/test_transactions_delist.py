import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _listing(db_id: int = 7, assetid: str = "asset-old", **overrides):
    purchase = {
        "_db_id": db_id,
        "name": "Test Item",
        "price": 10.0,
        "at": 123.0,
        "assetid": assetid,
        "listing": True,
    }
    purchase.update(overrides)
    return purchase


def test_delist_failure_is_structured_instead_of_internal_server_error(monkeypatch):
    """Regression for the old inner import that shadowed get_purchases."""
    from app.routes import transactions
    from app import steam_delist

    monkeypatch.setattr(transactions, "get_purchases", lambda: [_listing()])
    monkeypatch.setattr(transactions, "log", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        steam_delist,
        "delist_item",
        lambda *args, **kwargs: (False, None, "steam failed"),
    )

    result = transactions.api_delist_purchase(0)

    assert result == {"ok": False, "error": "steam failed"}


def test_delist_resolves_and_updates_by_stable_database_id(monkeypatch):
    from app.routes import transactions
    from app import steam_delist

    calls = []
    purchases = [
        _listing(db_id=11, assetid="wrong-asset"),
        _listing(db_id=22, assetid="target-asset", name="Target Item", at=456.0),
    ]
    monkeypatch.setattr(transactions, "get_purchases", lambda: purchases)
    monkeypatch.setattr(transactions, "log", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        steam_delist,
        "delist_item",
        lambda assetid, name, log_fn=None: (
            calls.append(("delist", assetid, name)) or (True, "asset-new", None)
        ),
    )
    monkeypatch.setattr(
        transactions,
        "update_purchase_by_id",
        lambda db_id, data: calls.append(("update", db_id, data)) or True,
    )
    monkeypatch.setattr(
        transactions,
        "update_purchase",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("positional update must not be used")
        ),
    )

    result = transactions.api_delist_purchase(0, db_id=22)

    assert result == {
        "ok": True,
        "assetid": "asset-new",
        "record_updated": True,
    }
    assert calls == [
        ("delist", "target-asset", "Target Item"),
        (
            "update",
            22,
            {
                "assetid": "asset-new",
                "listing": False,
                "listing_status": None,
            },
        ),
    ]


def test_delist_rejects_stale_database_id_without_calling_steam(monkeypatch):
    from app.routes import transactions
    from app import steam_delist

    monkeypatch.setattr(transactions, "get_purchases", lambda: [_listing(db_id=7)])
    monkeypatch.setattr(
        steam_delist,
        "delist_item",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("Steam must not be called for a stale record")
        ),
    )

    result = transactions.api_delist_purchase(0, db_id=999)

    assert result["ok"] is False
    assert "刷新" in result["error"]


def test_delist_converts_unexpected_steam_exception_to_business_error(monkeypatch):
    from app.routes import transactions
    from app import steam_delist

    monkeypatch.setattr(transactions, "get_purchases", lambda: [_listing()])
    monkeypatch.setattr(transactions, "log", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        steam_delist,
        "delist_item",
        lambda *args, **kwargs: (_ for _ in ()).throw(TimeoutError("timeout")),
    )

    result = transactions.api_delist_purchase(0)

    assert result["ok"] is False
    assert "TimeoutError" in result["error"]


def test_delist_reports_remote_success_when_local_update_fails(monkeypatch):
    from app.routes import transactions
    from app import steam_delist

    monkeypatch.setattr(transactions, "get_purchases", lambda: [_listing()])
    monkeypatch.setattr(transactions, "log", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        steam_delist,
        "delist_item",
        lambda *args, **kwargs: (True, "asset-new", None),
    )
    monkeypatch.setattr(
        transactions,
        "update_purchase_by_id",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            RuntimeError("database is locked")
        ),
    )

    result = transactions.api_delist_purchase(0)

    assert result["ok"] is True
    assert result["record_updated"] is False
    assert "勿重复下架" in result["warning"]


def _prepare_delist(monkeypatch, *, cancel_response, listing_index=None):
    from app import steam_delist

    index = listing_index if listing_index is not None else {
        "asset-old": {
            "listingid": "listing-1",
            "classid": "class-1",
            "instanceid": "0",
            "appid": "730",
            "contextid": "2",
            "category": "active",
        }
    }
    monkeypatch.setattr(
        steam_delist,
        "get_steam",
        lambda: {"cookies": "steamLoginSecure=token; sessionid=session", "steam_id": "steam-id"},
    )
    monkeypatch.setattr(steam_delist, "_fetch_listing_index", lambda cookies: (index, ""))
    monkeypatch.setattr(steam_delist, "create_market_session", lambda *a, **k: object())
    monkeypatch.setattr(
        steam_delist,
        "_get_assetids_by_class_instance",
        lambda *args, **kwargs: set(),
    )
    monkeypatch.setattr(steam_delist, "post_market", lambda *args, **kwargs: cancel_response)
    return steam_delist


class _Response:
    def __init__(self, status_code=200, payload=None, raises=False):
        self.status_code = status_code
        self._payload = payload
        self._raises = raises

    def json(self):
        if self._raises:
            raise ValueError("not json")
        return self._payload


@pytest.mark.parametrize(
    ("cancel_response", "error_fragment"),
    [
        (_Response(401, {"data": 21}), "Cookie"),
        (_Response(429, None), "限流"),
        (_Response(200, {"data": 8}), "code=8"),
        (_Response(200, None, raises=True), "结果未知"),
    ],
)
def test_delist_rejects_everything_but_a_confirmed_cancel(
    monkeypatch,
    cancel_response,
    error_fragment,
):
    steam_delist = _prepare_delist(monkeypatch, cancel_response=cancel_response)

    ok, new_assetid, error = steam_delist.delist_item("asset-old", "Test Item")

    assert ok is False
    assert new_assetid is None
    assert error_fragment in error


def test_delist_reports_missing_listing_without_touching_steam(monkeypatch):
    from app import steam_delist

    monkeypatch.setattr(
        steam_delist,
        "get_steam",
        lambda: {"cookies": "steamLoginSecure=token; sessionid=session", "steam_id": "steam-id"},
    )
    monkeypatch.setattr(steam_delist, "_fetch_listing_index", lambda cookies: ({}, ""))
    monkeypatch.setattr(
        steam_delist,
        "post_market",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("Steam must not be called without a listing id")
        ),
    )

    ok, new_assetid, error = steam_delist.delist_item("asset-old", "Test Item")

    assert ok is False
    assert new_assetid is None
    assert "未找到 assetid asset-old" in error


def test_delist_submits_cancel_sell_listing_once(monkeypatch):
    from app import steam_delist

    calls = []
    steam_delist = _prepare_delist(
        monkeypatch,
        cancel_response=_Response(200, {"data": 1}),
    )

    def record(url, **kwargs):
        calls.append((url, kwargs))
        return _Response(200, {"data": 1})

    monkeypatch.setattr(steam_delist, "post_market", record)

    ok, _new_assetid, _error = steam_delist.delist_item("asset-old", "Test Item")

    assert ok is True
    assert len(calls) == 1
    url, kwargs = calls[0]
    assert url == steam_delist.MARKET_ACTIONS_URL
    assert kwargs["json_body"] == {"m": "CancelSellListing", "mp": ["listing-1"]}
    assert kwargs["headers"]["x-valve-request-type"] == "mutationAction"


def test_inventory_query_distinguishes_failure_from_empty_inventory():
    from app import steam_delist

    class FailedSession:
        def get(self, *args, **kwargs):
            raise TimeoutError("timeout")

    class EmptyResponse:
        status_code = 200
        text = "{}"

        def json(self):
            return {"success": 1, "assets": [], "more_items": False}

    class EmptySession:
        def get(self, *args, **kwargs):
            return EmptyResponse()

    args = ("steam-id", "730", "2", "class-id", "0")

    assert (
        steam_delist._get_assetids_by_class_instance(FailedSession(), *args)
        is None
    )
    assert steam_delist._get_assetids_by_class_instance(
        EmptySession(),
        *args,
    ) == set()
