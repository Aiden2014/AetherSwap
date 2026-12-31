import copy
from unittest.mock import Mock

import pytest

from app import config_loader, inventory_cs2, state, steam_listings, sync_sold


def _prepare_sync(monkeypatch, purchases, *, confirmed=(), prices=None, inventory=(), error=""):
    store = Mock()
    store.get_purchases.side_effect = lambda: copy.deepcopy(purchases)
    store.get_sales.return_value = [{"name": "Existing sale"}]
    monkeypatch.setattr(state, "get_state", lambda: store)
    monkeypatch.setattr(
        config_loader, "get_steam_credentials", lambda: {"cookies": "steamLoginSecure=test"}
    )
    monkeypatch.setattr(inventory_cs2, "scan_cs2_inventory", lambda: (True, inventory, ""))

    def history(cookies, debug_fn=None, sold_assetids_out=None):
        sold_assetids_out.update(confirmed)
        sold_assetids_out.update(prices or {})
        return not error, dict(prices or {}), error

    monkeypatch.setattr(steam_listings, "fetch_my_history_sold", history)
    return store


def test_apply_history_sale_returns_only_changed_fields_and_keeps_first_sold_at():
    purchase = {"assetid": "1", "listing": True, "pending_receipt": True}

    changes = sync_sold.apply_history_sale(purchase, None, 100)

    assert changes == {
        "listing": False,
        "pending_receipt": False,
        "listing_status": "sold_pending_price",
        "sold_at": 100,
    }
    assert purchase == {"assetid": "1", **changes}
    assert sync_sold.apply_history_sale(purchase, None, 200) == {}
    assert sync_sold.apply_history_sale(purchase, 7.89, 300) == {
        "sale_price": 7.89,
        "listing_status": None,
    }
    assert sync_sold.apply_history_sale(purchase, 7.89, 400) == {}
    assert sync_sold.apply_history_sale(purchase, None, 500) == {}
    assert purchase["sold_at"] == 100
    assert purchase["sale_price"] == 7.89
    assert purchase["listing_status"] is None


@pytest.mark.parametrize("price", [0, -1, float("nan"), "invalid"])
def test_apply_history_sale_treats_unusable_prices_as_pending(price):
    purchase = {"sold_at": 0, "listing": False}
    assert sync_sold.apply_history_sale(purchase, price, 100) == {
        "listing_status": "sold_pending_price"
    }
    assert purchase["sold_at"] == 0


def test_manual_sync_marks_new_pending_and_fills_price_by_original_assetid(monkeypatch):
    purchases = [
        {"name": "Same", "assetid": "new", "listing": True},
        {"name": "Same", "assetid": 123, "listing": False, "sold_at": 80,
         "listing_status": "sold_pending_price"},
        {"name": "Same", "assetid": "missing", "listing_status": "sold_pending_price",
         "sold_at": 90},
        {"name": "Same", "assetid": "paid", "sale_price": 6, "sold_at": 30},
    ]
    store = _prepare_sync(
        monkeypatch, purchases, confirmed={"new", "paid"}, prices={"123": 7.89, "other": 99},
    )

    ok, result = sync_sold.run_sync_sold_from_history()

    assert ok
    assert result == {"updated": 2, "filled": 0, "sold_count": 4}
    fixed, sales = store.replace_transactions.call_args.args
    assert sales == store.get_sales.return_value
    assert fixed[0]["listing"] is False
    assert fixed[0]["listing_status"] == "sold_pending_price"
    assert fixed[0].get("sale_price") is None
    assert fixed[0]["sold_at"] > 0
    assert fixed[1]["sale_price"] == 7.89
    assert fixed[1]["sold_at"] == 80
    assert fixed[1]["listing_status"] is None
    assert fixed[2:] == purchases[2:]

    purchases[:] = fixed
    ok, result = sync_sold.run_sync_sold_from_history()
    assert ok and result["updated"] == 0
    store.replace_transactions.assert_called_once()


def test_manual_inventory_fill_cannot_rebind_sales_or_infer_a_sale_by_name(monkeypatch):
    purchases = [
        {"name": "Same", "listing_status": "sold_pending_price", "sold_at": 13},
        {"name": "Same", "sale_price": 15, "sold_at": 12},
        {"name": "Same", "listing_status": "error"},
    ]
    store = _prepare_sync(
        monkeypatch, purchases, confirmed={"pending"}, prices={"paid": 55},
        inventory=[{"name": "Same", "assetid": aid} for aid in ("paid", "pending", "held")],
    )

    ok, result = sync_sold.run_sync_sold_from_history()

    assert ok
    assert result == {"updated": 0, "filled": 1, "sold_count": 2}
    fixed, _ = store.replace_transactions.call_args.args
    assert fixed[:2] == purchases[:2]
    assert fixed[2]["assetid"] == "held"
    assert fixed[2]["listing_status"] is None


def test_manual_sync_discards_partial_history_on_failure(monkeypatch):
    purchases = [
        {"name": "Same", "assetid": "pending", "listing_status": "sold_pending_price"},
        {"name": "Same", "assetid": "active", "listing": True},
        {"name": "Same"},
    ]
    store = _prepare_sync(
        monkeypatch, purchases, confirmed={"active"}, prices={"pending": 88},
        inventory=[{"name": "Same", "assetid": "spare"}], error="第二页失败",
    )

    assert sync_sold.run_sync_sold_from_history() == (False, {"error": "第二页失败"})
    store.replace_transactions.assert_not_called()
