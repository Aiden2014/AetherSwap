from unittest.mock import Mock

import pytest


def test_confirmed_sold_without_price_is_not_kept_as_holding(monkeypatch):
    from app import steam_listings
    from app.services import workers

    purchase = {
        "_db_id": 41,
        "assetid": "asset-123",
        "listing": True,
        "listing_status": None,
    }
    updates = []
    inventory_updates = []
    sleep_calls = [0]

    monkeypatch.setattr(
        workers,
        "load_app_config_validated",
        lambda: {"pipeline": {"listing_check_interval_seconds": 60}},
    )
    monkeypatch.setattr(workers, "is_steam_background_allowed", lambda: True)
    monkeypatch.setattr(workers, "get_purchases", lambda: [purchase.copy()])
    monkeypatch.setattr(workers, "get_steam_credentials", lambda: {"cookies": "sessionid=x"})
    monkeypatch.setattr(
        steam_listings,
        "fetch_my_listings",
        lambda *_args, **_kwargs: (True, set(), "", {}),
    )

    def read_history(*_args, sold_assetids_out=None, **_kwargs):
        assert sold_assetids_out is not None
        sold_assetids_out.add("asset-123")
        return True, {}, ""

    monkeypatch.setattr(steam_listings, "fetch_my_history_sold", read_history)
    monkeypatch.setattr(
        workers,
        "update_purchase_by_id",
        lambda db_id, fields: updates.append((db_id, fields.copy())) or True,
    )
    monkeypatch.setattr(
        workers,
        "scan_cs2_inventory",
        lambda: (True, [{"assetid": "remaining-asset"}], ""),
    )
    monkeypatch.setattr(workers, "set_inventory", lambda items: inventory_updates.append(items))
    monkeypatch.setattr(workers, "log", Mock())

    def stop_after_one_cycle(_seconds):
        sleep_calls[0] += 1
        if sleep_calls[0] > 1:
            raise KeyboardInterrupt()

    monkeypatch.setattr(workers.time, "sleep", stop_after_one_cycle)

    with pytest.raises(KeyboardInterrupt):
        workers.listing_check_worker()

    assert len(updates) == 1
    db_id, fields = updates[0]
    assert db_id == 41
    assert fields["sold_at"] > 0
    assert fields["listing"] is False
    assert fields["listing_status"] == "sold_pending_price"
    assert inventory_updates == [[{"assetid": "remaining-asset"}]]


def test_retry_price_without_active_listings_does_not_repeat_sale(monkeypatch):
    from app import steam_listings
    from app.services import workers

    purchase = {
        "assetid": "123", "listing": False, "name": "A", "sold_at": 100,
        "listing_status": "sold_pending_price",
    }
    monkeypatch.setattr(workers, "get_purchases", lambda: [purchase.copy()])
    monkeypatch.setattr(workers, "get_steam_credentials", lambda: {"cookies": "test"})
    listings = Mock()
    scan = Mock()
    monkeypatch.setattr(steam_listings, "fetch_my_listings", listings)
    monkeypatch.setattr(workers, "scan_cs2_inventory", scan)
    history = Mock(side_effect=[
        (True, {"other": 1}, ""),
        (True, {"123": 12.34}, ""),
    ])
    monkeypatch.setattr(steam_listings, "fetch_my_history_sold", history)
    update = Mock(side_effect=lambda idx, patch: purchase.update(patch) or True)
    monkeypatch.setattr(workers, "update_purchase", update)

    workers._sync_market_sales({})
    update.assert_not_called()
    workers._sync_market_sales({})
    workers._sync_market_sales({})
    assert history.call_count == 2
    update.assert_called_once_with(0, {"sale_price": 12.34, "listing_status": None})
    assert purchase["sold_at"] == 100
    listings.assert_not_called()
    scan.assert_not_called()


@pytest.mark.parametrize("failure", ["listings", "history", "manual_sale"])
def test_uncertain_snapshot_or_concurrent_edit_does_not_overwrite_sale(monkeypatch, failure):
    from app import steam_listings
    from app.services import workers

    purchase = {"_db_id": 7, "assetid": "123", "listing": True}
    monkeypatch.setattr(workers, "get_purchases", lambda: [purchase.copy()])
    monkeypatch.setattr(workers, "get_steam_credentials", lambda: {"cookies": "test"})
    monkeypatch.setattr(workers, "log", Mock())
    monkeypatch.setattr(steam_listings, "fetch_my_listings", Mock(
        return_value=(failure != "listings", set(), "HTTP 503", {}),
    ))

    def history(cookies, *, debug_fn, sold_assetids_out):
        sold_assetids_out.add("123")
        if failure == "manual_sale":
            purchase.update(listing=False, sale_price=42)
        return failure != "history", {"123": 1}, "HTTP 503"

    monkeypatch.setattr(steam_listings, "fetch_my_history_sold", history)
    update = Mock()
    monkeypatch.setattr(workers, "update_purchase_by_id", update)
    workers._sync_market_sales({})
    update.assert_not_called()


def test_pending_sale_is_excluded_from_holdings_report_and_live_prices(monkeypatch):
    from app import shared_market
    from app.routes import transactions
    from app.services import workers

    rows = [
        {"type": "purchase", "name": "A", "price": 40, "listing_status": "sold_pending_price"},
        {"type": "purchase", "name": "B", "price": 10, "market_price": 15},
    ]
    prices = Mock(return_value={"B": 20})
    monkeypatch.setattr(workers, "get_purchases", lambda: rows)
    monkeypatch.setattr(shared_market, "batch_fetch_prices", prices)
    monkeypatch.setattr(transactions, "batch_fetch_prices", prices)
    assert workers._priced_holdings() == [{**rows[1], "current_market_price": 20}]
    transactions._enrich_purchases_with_current_prices(rows)
    assert "current_market_price" not in rows[0]
    assert prices.call_count == 2
    assert all(call.args == ({"B"},) for call in prices.call_args_list)
