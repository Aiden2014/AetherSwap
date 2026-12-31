import copy
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _prepare_repair(
    monkeypatch, tmp_path, purchases, *, inventory=None, sold=None, sold_names=None,
    listings=None, listing_names=None, confirmed=(), failure=None,
):
    from app import repair_error_records
    from app import inventory_cs2
    from app import steam_listings
    from app import state

    credentials_file = tmp_path / "credentials.json"
    credentials_file.write_text(
        json.dumps({"steam": {"cookies": "steamLoginSecure=x; sessionid=y"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(repair_error_records, "CREDENTIALS_FILE", credentials_file)
    monkeypatch.setattr(state, "get_purchases", lambda: copy.deepcopy(purchases))
    monkeypatch.setattr(state, "get_sales", lambda: [])
    monkeypatch.setattr(
        inventory_cs2,
        "scan_cs2_inventory",
        lambda: (failure != "inventory", copy.deepcopy(inventory or []), ""),
    )

    def history(cookies, debug_fn=None, sold_assetids_out=None):
        sold_assetids_out.update(confirmed)
        sold_assetids_out.update(sold or {})
        return failure != "history", dict(sold or {}), dict(sold_names or {}), ""

    monkeypatch.setattr(steam_listings, "fetch_my_history_sales", history)
    monkeypatch.setattr(
        steam_listings,
        "fetch_my_listings",
        lambda cookies, debug_fn=None: (
            failure != "listings",
            set(listings or []),
            "",
            copy.deepcopy(listing_names or {}),
        ),
    )
    replaced = {}
    monkeypatch.setattr(
        state,
        "replace_transactions",
        lambda new_purchases, new_sales: replaced.setdefault(
            "purchases",
            copy.deepcopy(new_purchases),
        ),
    )
    return repair_error_records, replaced


def test_rebuild_preserves_sold_record_when_history_misses_it_even_if_inventory_has_same_name(monkeypatch, tmp_path):
    purchases = [
        {
            "name": "AK-47 | Redline",
            "assetid": "sold-aid",
            "sale_price": 12.34,
            "sold_at": 1000,
            "listing": False,
        },
        {
            "name": "USP-S | Flashback",
            "assetid": "stale-aid",
            "listing": True,
        },
    ]
    repair, replaced = _prepare_repair(
        monkeypatch,
        tmp_path,
        purchases,
        inventory=[
            {"assetid": "new-inventory-aid", "market_hash_name": "AK-47 | Redline"},
            {"assetid": "fresh-aid", "market_hash_name": "USP-S | Flashback"},
        ],
    )

    ok, result = repair.run()

    assert ok is True
    assert result["total"] == 2
    assert result["filled"] == 1
    assert result["preserved_sold"] == 1
    fixed = replaced["purchases"]
    assert fixed[0]["assetid"] == "sold-aid"
    assert fixed[0]["sale_price"] == 12.34
    assert fixed[0]["sold_at"] == 1000
    assert fixed[1]["assetid"] == "fresh-aid"
    assert fixed[1]["listing"] is False
    assert fixed[1]["listing_status"] is None
    assert fixed[1].get("sale_price") is None


def test_rebuild_marks_original_assetid_sold_when_assetid_is_in_sold_history(monkeypatch, tmp_path):
    purchases = [
        {
            "name": "Glock-18 | Umbral Rabbit",
            "assetid": "sold-aid",
            "listing": False,
            "listing_status": "error",
        }
    ]
    repair, replaced = _prepare_repair(
        monkeypatch,
        tmp_path,
        purchases,
        sold={"sold-aid": 7.89},
        sold_names={"sold-aid": "Glock-18 | Umbral Rabbit"},
    )

    ok, result = repair.run()

    assert ok is True
    assert result["filled"] == 1
    fixed = replaced["purchases"][0]
    assert fixed["assetid"] == "sold-aid"
    assert fixed["sale_price"] == 7.89
    assert fixed["sold_at"] is not None
    assert fixed["listing"] is False
    assert fixed["listing_status"] is None


def test_rebuild_preserves_confirmed_sales_against_conflicting_candidates(monkeypatch, tmp_path):
    purchases = [
        {"name": "Same", "assetid": "pending", "listing_status": "sold_pending_price",
         "listing": False, "sold_at": 10},
        {"name": "Same", "assetid": "paid", "sale_price": 8, "sold_at": 20, "listing": False},
        {"name": "Same", "listing_status": "sold_pending_price", "listing": False},
        {"name": "Same", "assetid": "active", "listing": False},
        {"name": "Same"},
    ]
    repair, replaced = _prepare_repair(
        monkeypatch, tmp_path, purchases,
        inventory=[{"assetid": aid, "name": "Same"} for aid in ("paid", "active", "spare")],
        listings=["pending"], listing_names={"pending": "Same"},
        sold={"unrelated": 99},
        sold_names={"unrelated": "Same"},
    )

    ok, result = repair.run()

    assert ok
    assert (result["preserved_sold"], result["filled"], result["missing"]) == (3, 2, 0)
    fixed = replaced["purchases"]
    for original, row in zip(purchases[:3], fixed[:3]):
        assert row.get("assetid") == original.get("assetid")
        assert row.get("listing_status") == original.get("listing_status")
        assert row.get("sold_at") == original.get("sold_at")
        assert row.get("sale_price") == original.get("sale_price")
        assert row["listing"] is False
    assert [row["assetid"] for row in fixed[3:]] == ["active", "spare"]
    assert all(row["listing_status"] is None for row in fixed[3:])


@pytest.mark.parametrize("failure", ["inventory", "listings", "history"])
def test_partial_rebuild_only_applies_exact_confirmed_sales(monkeypatch, tmp_path, failure):
    purchases = [
        {"name": "Same", "assetid": "pending", "listing_status": "sold_pending_price",
         "sold_at": 12, "listing": False},
        {"name": "Same", "assetid": "new", "listing": True},
        {"name": "Same", "assetid": "held", "listing": False},
        {"name": "Same", "assetid": "listed", "listing": True},
        {"name": "Other", "assetid": "unseen", "listing": True},
        {"name": "Same", "listing_status": "error"},
        {"name": "Same", "assetid": "paid", "sale_price": 9, "sold_at": 10},
    ]
    repair, replaced = _prepare_repair(
        monkeypatch, tmp_path, purchases, failure=failure,
        inventory=[{"name": "Same", "assetid": aid} for aid in ("listed", "spare")],
        listings=["held", "spare-listing"], listing_names={"held": "Same", "spare-listing": "Same"},
        confirmed={"new"}, sold={"pending": 23, "unrelated": 42}, sold_names={"unrelated": "Same"},
    )

    ok, result = repair.run()

    assert ok
    if failure == "history":
        assert result["changed"] == 0
        assert not replaced
        return
    assert result["changed"] == 2
    fixed = replaced["purchases"]
    assert fixed[0] == {**purchases[0], "sale_price": 23, "listing_status": None}
    assert fixed[1]["listing_status"] == "sold_pending_price"
    assert fixed[1]["listing"] is False
    assert fixed[1]["sold_at"] > 0
    assert fixed[2:] == purchases[2:]


def test_rebuild_confirms_and_prices_only_original_assetids(monkeypatch, tmp_path):
    purchases = [
        {"name": "Same", "assetid": "new", "listing": True},
        {"name": "Same", "assetid": "old", "listing_status": "sold_pending_price",
         "listing": False, "sold_at": 42},
        {"name": "Same", "assetid": "paid", "sale_price": 5, "sold_at": 12},
        {"name": "Same", "listing_status": "error"},
    ]
    repair, replaced = _prepare_repair(
        monkeypatch, tmp_path, purchases,
        inventory=[{"assetid": "new", "name": "Same"}],
        listings=["new", "unrelated"], listing_names={"new": "Same", "unrelated": "Same"},
        sold={"old": 9.25, "unrelated": 101},
        confirmed={"new", "paid", "unknown"},
        sold_names={"old": "Same", "unrelated": "Same", "unknown": "Same"},
    )

    ok, result = repair.run()

    assert ok
    assert (result["filled"], result["preserved_sold"], result["missing"]) == (2, 1, 1)
    new, old, paid, missing = replaced["purchases"]
    assert new["assetid"] == "new"
    assert new["listing"] is False
    assert new["listing_status"] == "sold_pending_price"
    assert new.get("sale_price") is None
    assert new["sold_at"] > 0
    assert old["assetid"] == "old"
    assert old["sale_price"] == 9.25
    assert old["sold_at"] == 42
    assert old["listing_status"] is None
    assert (paid["sale_price"], paid["sold_at"]) == (5, 12)
    assert missing["assetid"] is None
    assert missing["listing_status"] == "error"


def test_rebuild_keeps_pending_when_all_sources_are_empty(monkeypatch, tmp_path):
    purchases = [{"name": "Same", "assetid": "pending", "listing": False,
                  "listing_status": "sold_pending_price", "sold_at": 100}]
    repair, replaced = _prepare_repair(monkeypatch, tmp_path, purchases)

    ok, result = repair.run()

    assert ok
    assert (result["preserved_sold"], result["missing"], result["changed"]) == (1, 0, 0)
    assert not replaced


def test_rebuild_uses_exact_name_matching_for_missing_assetid(monkeypatch, tmp_path):
    purchases = [
        {
            "name": "AK-47 | Redline (Minimal Wear)",
            "listing_status": "error",
        }
    ]
    repair, replaced = _prepare_repair(
        monkeypatch,
        tmp_path,
        purchases,
        inventory=[{"assetid": "wrong-aid", "market_hash_name": "AK-47 | Redline"}],
    )

    ok, result = repair.run()

    assert ok is True
    assert result["filled"] == 0
    assert result["missing"] == 1
    fixed = replaced["purchases"][0]
    assert fixed.get("assetid") is None
    assert fixed["listing_status"] == "error"


def test_rebuild_clears_stale_unsold_assetid_when_not_seen_anywhere(monkeypatch, tmp_path):
    purchases = [
        {
            "name": "M4A1-S | Guardian",
            "assetid": "ghost-aid",
            "listing": True,
            "listing_status": None,
            "sale_price": None,
        }
    ]
    repair, replaced = _prepare_repair(monkeypatch, tmp_path, purchases)

    ok, result = repair.run()

    assert ok is True
    assert result["filled"] == 0
    assert result["missing"] == 1
    fixed = replaced["purchases"][0]
    assert fixed["assetid"] is None
    assert fixed["listing"] is False
    assert fixed["listing_status"] == "error"
    assert fixed["sale_price"] is None


def test_rebuild_keeps_pending_receipt_when_not_seen_anywhere(monkeypatch, tmp_path):
    purchases = [
        {
            "name": "Desert Eagle | Trigger Discipline",
            "assetid": "pending-aid",
            "pending_receipt": True,
            "listing": False,
        }
    ]
    repair, replaced = _prepare_repair(monkeypatch, tmp_path, purchases)

    ok, result = repair.run()

    assert ok is True
    assert result["filled"] == 0
    assert result["missing"] == 1
    assert "purchases" not in replaced


def test_fetch_sold_with_names_delegates_to_market_history_action(monkeypatch):
    from app import repair_error_records, steam_listings

    captured = {}

    def fake_fetch(cookies, debug_fn=None, sold_assetids_out=None):
        captured["cookies"] = cookies
        return True, {"1001": 11.5}, {"1001": "AK-47 | Redline"}, ""

    monkeypatch.setattr(steam_listings, "fetch_my_history_sales", fake_fetch)

    sold, names = repair_error_records._fetch_sold_with_names({"steamLoginSecure": "x"})

    assert captured["cookies"] == {"steamLoginSecure": "x"}
    assert sold == {"1001": 11.5}
    assert names == {"1001": "AK-47 | Redline"}


def test_fetch_sold_with_names_raises_when_history_action_fails(monkeypatch):
    from app import repair_error_records, steam_listings

    monkeypatch.setattr(
        steam_listings,
        "fetch_my_history_sales",
        lambda cookies, debug_fn=None, sold_assetids_out=None: (False, {}, {}, "未登录 Steam"),
    )

    with pytest.raises(RuntimeError, match="未登录 Steam"):
        repair_error_records._fetch_sold_with_names({"steamLoginSecure": "x"})
