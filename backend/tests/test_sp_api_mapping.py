"""SP-API response models and mapping, using synthetic fixtures built from Amazon's documented
schemas. Passing these tests shows the code matches the *documentation*; it is not proof that
real Amazon responses match (see docs/SP_API_SCHEMA_ASSUMPTIONS.md)."""

import dataclasses
import json
import logging
from decimal import Decimal
from pathlib import Path

import pytest

from app.integrations.sp_api.http import SpApiUnexpectedResponse
from app.integrations.sp_api.mapping import (
    InventoryRecord,
    MalformedRecordsError,
    OrderLineRecord,
    OrderRecord,
    listing_status,
    parse_inventory_page,
    parse_listings_page,
    parse_orders_page,
    require_clean,
)
from app.integrations.sp_api.models import ListingIssue, Order
from app.jobs.sanity import SuspectDataError

FIXTURES = Path(__file__).parent / "fixtures" / "sp_api"
US = "ATVPDKIKX0DER"


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def by_key(records, attr):
    return {getattr(r, attr): r for r in records}


def reasons_of(page, key):
    return " | ".join(" ".join(r.reasons) for r in page.rejected if r.key == key)


def test_all_fixtures_are_marked_synthetic():
    for f in FIXTURES.glob("*.json"):
        assert "_synthetic" in json.loads(f.read_text(encoding="utf-8")), f.name


# --- listings ------------------------------------------------------------------------------


def test_listings_mapping():
    page = parse_listings_page(load("listings_page1.json"), marketplace_id=US)
    assert page.clean and page.next_token == "SYN-LISTINGS-PAGE-2" and len(page.records) == 8
    r = by_key(page.records, "sku")

    parent = r["SYN-TEE"]
    assert parent.is_parent and parent.child_skus == ("SYN-TEE-S", "SYN-TEE-M")
    assert parent.parent_sku is None and parent.variation_theme == "SIZE"
    assert parent.status == "inactive"          # DISCOVERABLE only: not buyable
    assert parent.variation_values == {}        # values belong to children

    small = r["SYN-TEE-S"]
    assert (small.parent_sku, small.is_parent, small.status) == ("SYN-TEE", False, "active")
    assert small.variation_values == {"size": "Small"}
    assert small.price == Decimal("24.99") and small.currency == "USD"  # B2C, not the B2B 21.00
    assert small.asin == "B0SYNTH001" and small.fn_sku == "X00SYNTH01"
    assert small.issue_counts == {"WARNING": 1}
    assert small.amazon_statuses == ("BUYABLE", "DISCOVERABLE")

    mug = r["SYN-MUG"]
    assert mug.parent_sku is None and not mug.is_parent and mug.child_skus == ()  # package != variation


def test_listing_statuses_from_documented_fields_only():
    r = by_key(parse_listings_page(load("listings_page1.json"), marketplace_id=US).records, "sku")
    assert r["SYN-SUPPRESSED"].status == "suppressed"   # LISTING_SUPPRESSED + NOT_EXEMPT
    assert r["SYN-EXEMPT"].status == "active"           # suppression action but exempt
    assert r["SYN-NEWSTATUS"].status == "unknown"       # undocumented value: never "active"


@pytest.mark.parametrize("statuses, expected", [
    (["BUYABLE"], "active"), (["BUYABLE", "DISCOVERABLE"], "active"), (["DISCOVERABLE"], "inactive"),
    ([], "inactive"), (["NEW_THING"], "unknown"), (["NEW_THING", "BUYABLE"], "active"),
    (["buyable"], "active")])
def test_listing_status_table(statuses, expected):
    assert listing_status(statuses, None) == expected


def test_suppression_needs_not_exempt_status():
    def issue(exemption):
        return ListingIssue.model_validate({
            "code": "1", "message": "m", "severity": "ERROR", "categories": [],
            "enforcements": {"actions": [{"action": "LISTING_SUPPRESSED"}],
                             "exemption": {"status": exemption}}})
    assert listing_status(["BUYABLE"], [issue("NOT_EXEMPT")]) == "suppressed"
    assert listing_status(["BUYABLE"], [issue("EXEMPT")]) == "active"
    assert listing_status(["BUYABLE"], [issue("SOMETHING_NEW")]) == "active"


def test_missing_variation_value_and_ambiguous_parent_are_safe_and_reported():
    page = parse_listings_page(load("listings_page1.json"), marketplace_id=US)
    r = by_key(page.records, "sku")
    assert r["SYN-TEE-M"].variation_values == {"size": None}      # theme says size; none found
    assert r["SYN-TWO-PARENTS"].parent_sku is None                # never guess between parents
    assert any("SYN-TEE-M" in w and "size" in w for w in page.warnings)
    assert any("SYN-TWO-PARENTS" in w for w in page.warnings)


def test_listing_with_only_required_fields():
    page = parse_listings_page(load("listings_page2_last.json"), marketplace_id=US)
    (rec,) = page.records
    assert page.clean and page.next_token is None
    assert (rec.asin, rec.title, rec.price, rec.currency, rec.parent_sku) == (None,) * 5
    assert rec.status == "inactive" and rec.issue_counts == {}


def test_malformed_listings_are_rejected_individually_and_reported():
    page = parse_listings_page(load("listings_malformed.json"), marketplace_id=US)
    assert [rec.sku for rec in page.records] == ["SYN-OK"]
    assert sorted(r.key for r in page.rejected) == sorted([
        "#0", "SYN-NO-PRODUCT-TYPE", "SYN-BAD-PRICE", "SYN-NAIVE-DATE", "SYN-OTHER-MARKETPLACE",
        "SYN-OK", "#7"])
    assert "productType" in reasons_of(page, "SYN-NO-PRODUCT-TYPE")
    assert "no summary for marketplace" in reasons_of(page, "SYN-OTHER-MARKETPLACE")
    assert "duplicate" in reasons_of(page, "SYN-OK")
    assert "timezone" in reasons_of(page, "SYN-NAIVE-DATE").lower()
    assert "twelve" not in reasons_of(page, "SYN-BAD-PRICE")   # values never echoed
    assert not page.clean
    with pytest.raises(MalformedRecordsError) as exc:
        require_clean(page, "Listings")
    assert isinstance(exc.value, SuspectDataError)            # job would be "suspect"
    assert "7 record(s)" in str(exc.value) and "Nothing was saved" in str(exc.value)


# --- orders --------------------------------------------------------------------------------


def test_orders_mapping():
    page = parse_orders_page(load("orders_page1.json"), marketplace_id=US)
    assert page.clean and page.next_token == "SYN-ORDERS-PAGE-2"
    r = by_key(page.records, "order_id")

    shipped = r["999-0000000-0000001"]
    assert (shipped.status, shipped.amazon_status, shipped.fulfillment_channel) == (
        "Shipped", "SHIPPED", "AFN")
    assert shipped.order_total == Decimal("49.98") and shipped.currency == "USD"
    assert shipped.lines == (OrderLineRecord("SYN-ITEM-1", "SYN-TEE-S", "B0SYNTH001", 2,
                                             Decimal("24.99"), "USD"),)
    assert shipped.created_at.tzinfo is not None

    assert r["999-0000000-0000002"].status == "Canceled"
    pending = r["999-0000000-0000003"]
    assert pending.order_total is None and pending.fulfillment_channel is None
    assert pending.marketplace_id is None and pending.lines[0].unit_price is None
    assert any("999-0000000-0000003" in w and "grandTotal" in w for w in page.warnings)

    partial = r["999-0000000-0000004"]
    assert partial.status == "PartiallyShipped" and partial.fulfillment_channel == "MFN"
    assert [ln.seller_sku for ln in partial.lines] == ["SYN-TEE-S", "SYN-MUG"]

    last = parse_orders_page(load("orders_page2_last.json"), marketplace_id=US)
    assert last.next_token is None and last.records[0].status == "Unfulfillable"


def test_malformed_orders_are_rejected_not_guessed():
    page = parse_orders_page(load("orders_malformed.json"), marketplace_id=US)
    assert [o.order_id for o in page.records] == ["999-0000000-0000099"]
    expected = {"#0": "orderId", "999-BAD-STATUS": "unknown fulfillmentStatus",
                "999-NO-FULFILLMENT": "FULFILLMENT", "999-NO-SKU": "sellerSku",
                "999-NEGATIVE-QTY": "quantityOrdered", "999-BAD-MONEY": "amount",
                "999-OTHER-MARKET": "marketplace", "999-NO-ITEMS": "no orderItems"}
    assert {r.key for r in page.rejected} == set(expected)
    for key, fragment in expected.items():
        assert fragment in reasons_of(page, key), key
    with pytest.raises(MalformedRecordsError):
        require_clean(page, "Orders")


# --- personal data -------------------------------------------------------------------------

PII_VALUES = ("SYNTHETIC-PII", "synthetic-pii@example.invalid", "SYNTHETIC-PII-ZIP")


def test_models_and_records_have_no_personal_data_fields():
    assert not {"buyer", "recipient", "payment", "tax"} & set(Order.model_fields)
    forbidden = ("buyer", "recipient", "address", "ship", "state", "city", "postal", "email",
                 "phone", "name")
    for record in (OrderRecord, OrderLineRecord):
        for f in dataclasses.fields(record):
            assert not any(word in f.name for word in forbidden), (record.__name__, f.name)


def test_personal_data_in_a_response_is_discarded_and_counted(caplog):
    caplog.set_level(logging.DEBUG)
    page = parse_orders_page(load("orders_with_personal_data.json"), marketplace_id=US)
    assert page.clean and page.personal_data_discarded == 1
    dumped = repr(page.records) + repr(page.warnings) + caplog.text
    for value in PII_VALUES:
        assert value not in dumped
    assert page.records[0].order_total == Decimal("24.99")


def test_personal_data_never_appears_in_rejection_messages():
    body = load("orders_with_personal_data.json")
    body["orders"][0]["fulfillment"]["fulfillmentStatus"] = "ON_THE_MOON"
    page = parse_orders_page(body, marketplace_id=US)
    with pytest.raises(MalformedRecordsError) as exc:
        require_clean(page, "Orders")
    for value in PII_VALUES:
        assert value not in str(exc.value) and value not in repr(page.rejected)


# --- inventory -----------------------------------------------------------------------------


def test_inventory_mapping_keeps_documented_components_separate():
    page = parse_inventory_page(load("inventory_page1.json"))
    assert page.clean and page.next_token == "SYN-INVENTORY-PAGE-2"
    r = by_key(page.records, "seller_sku")
    tee = r["SYN-TEE-S"]
    assert (tee.fulfillable, tee.inbound_working, tee.inbound_shipped, tee.inbound_receiving) == (
        120, 30, 10, 5)
    assert (tee.reserved, tee.unfulfillable, tee.researching, tee.total) == (4, 2, 0, 165)
    assert not hasattr(tee, "inbound")  # no pre-summed inbound figure: stages differ in meaning


def test_missing_quantities_stay_unknown_not_zero():
    page = parse_inventory_page(load("inventory_page1.json"))
    r = by_key(page.records, "seller_sku")
    medium, mug = r["SYN-TEE-M"], r["SYN-MUG"]
    assert medium.fulfillable == 0 and medium.reserved is None and medium.unfulfillable is None
    assert mug.fulfillable is None and mug.inbound_shipped == 50 and mug.inbound_working is None
    assert any("SYN-MUG" in w and "fulfillableQuantity" in w for w in page.warnings)
    last = parse_inventory_page(load("inventory_page2_last.json"))
    assert last.next_token is None and last.records[0] == InventoryRecord(
        "SYN-MINIMAL", None, None, None, 7, None, None, None, None, None, None, None, None)


def test_malformed_inventory_is_rejected():
    page = parse_inventory_page(load("inventory_malformed.json"))
    assert [x.seller_sku for x in page.records] == ["SYN-OK"]
    keys = {r.key for r in page.rejected}
    assert keys == {"B0SYNTH009", "SYN-NO-DETAILS", "SYN-NEGATIVE", "SYN-STRING-QTY",
                    "SYN-BAD-NESTED", "SYN-OK"}
    assert "details=true" in reasons_of(page, "SYN-NO-DETAILS")
    assert "lots" not in reasons_of(page, "SYN-STRING-QTY")


# --- page-level structure, pagination and empty results -------------------------------------


@pytest.mark.parametrize("parser, body", [
    (lambda b: parse_listings_page(b, marketplace_id=US), {"numberOfResults": 0}),
    (lambda b: parse_listings_page(b, marketplace_id=US), {"items": {"sku": "x"}}),
    (lambda b: parse_orders_page(b, marketplace_id=US), {"order": []}),
    (lambda b: parse_orders_page(b, marketplace_id=US),
     {"orders": [], "errors": [{"code": "InternalFailure", "message": "x"}]}),
    (parse_inventory_page, {"inventorySummaries": []}),
    (parse_inventory_page, {"payload": None}),
    (parse_inventory_page, ["not", "an", "object"]),
])
def test_bad_page_structure_refuses_the_whole_page(parser, body):
    with pytest.raises(SpApiUnexpectedResponse, match="Nothing was saved"):
        parser(body)


@pytest.mark.parametrize("pagination", [None, {}, {"nextToken": ""}, {"nextToken": 123}, "x"])
def test_absent_or_invalid_next_token_means_last_page(pagination):
    body = load("orders_empty.json")
    if pagination is not None:
        body["pagination"] = pagination
    assert parse_orders_page(body, marketplace_id=US).next_token is None


def test_empty_pages_are_clean_but_empty():
    """An empty page is structurally valid. Whether *empty* is believable is decided by the job
    with app.jobs.sanity.require_nonempty (an empty result never counts as healthy by itself)."""
    for page in (parse_listings_page(load("listings_empty.json"), marketplace_id=US),
                 parse_orders_page(load("orders_empty.json"), marketplace_id=US),
                 parse_inventory_page(load("inventory_empty.json"))):
        assert page.clean and page.records == [] and page.next_token is None
    from app.jobs.sanity import require_nonempty
    with pytest.raises(SuspectDataError):
        require_nonempty("Catalog", 0, known=0, live=True)


def test_money_accepts_documented_decimal_strings_exactly():
    page = parse_orders_page(load("orders_page1.json"), marketplace_id=US)
    total = by_key(page.records, "order_id")["999-0000000-0000004"].order_total
    assert total == Decimal("37.49") and isinstance(total, Decimal)
