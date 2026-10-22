# SP-API response models: schema assumptions and open questions

The models in `backend/app/integrations/sp_api/models.py` and the mapping in `mapping.py` were built from Amazon's **published documentation** (developer-docs.amazon, checked October 2026). The test fixtures in `backend/tests/fixtures/sp_api/` are **synthetic**, hand-written from those same docs.

> **Limitation:** passing tests prove the code matches the documentation. They do **not** prove that real Amazon responses match. Every item below must be checked against the first real (or sandbox) responses before live data is trusted. Sandbox responses are protocol tests only; they say nothing about the client's actual account.

## How bad data is handled

| Level | What happens |
|---|---|
| **Page** (missing top-level list, `errors` array, not a JSON object) | `SpApiUnexpectedResponse`. The whole page is refused and nothing from it is saved. |
| **Record** (fails the documented schema or a safety rule) | Becomes a `RejectedRecord` with the SKU or order ID and the reasons. Reasons never contain field values. |
| **Any rejection in a batch** | `require_clean()` raises `MalformedRecordsError`, which is a `SuspectDataError`. The job is recorded as **suspect**, never "succeeded", an alert is raised, and nothing is saved. Commit 3 applies this to the jobs. |
| **Warnings** (e.g. a missing variation value, no order total yet) | The record is kept and the warning is reported with the sync. |
| **Empty page** | Structurally valid. Whether "empty" is believable is decided by `require_nonempty()` in the job. Empty is never treated as healthy on its own. |

## Assumptions to verify

### Listings Items API v2021-08-01 (`searchListingsItems`)
1. The top-level `items` array is treated as required. The `ItemSearchResults` required list wasn't visible in the docs we read.
2. **Variation values** (e.g. the actual size "Small") live in the free-form, product-type-specific `attributes` object. We assume `attributes[<theme attribute>]` is a list of objects with a string `value` and an optional `marketplace_id`. Anything else maps to `None` with a warning.
3. Theme attribute **names differ by product type** (e.g. `size`, `size_name`). We store a generic `variation_values` map and don't invent a single "size" field.
4. Status mapping uses only documented fields:
   * `suppressed`: an issue enforces `LISTING_SUPPRESSED` with exemption `NOT_EXEMPT`
   * `active`: `BUYABLE`
   * `inactive`: only documented values, without `BUYABLE`
   * `unknown`: any undocumented value without `BUYABLE`; it's never assumed active

   `SEARCH_SUPPRESSED` and `ATTRIBUTE_SUPPRESSED` are counted as issues but don't mark the listing suppressed.
5. Parent and child links come only from `relationships` of type `VARIATION`. `PACKAGE_HIERARCHY` is ignored. If a child lists more than one parent, the parent is left unset and a warning is raised.
6. `price` is the `B2C` offer for the configured marketplace. B2B prices are ignored.
7. `searchListingsItems` can page through at most **1,000 SKUs**. Larger catalogs would need the Reports API.

### Orders API v2026-01-01 (`searchOrders`)
8. The docs don't say which data sets are returned when `includedData` is omitted. We will request `FULFILLMENT,PROCEEDS` explicitly. A missing `fulfillment` block rejects the order; a missing `proceeds` block gives a warning and an unknown total (common for pending orders).
9. **Decided (commit 3):** it's stored only as the order total and isn't treated as revenue or used in financial KPIs until confirmed (see `SP_API_SYNC_RECOVERY.md`). **Business meaning of `proceeds.grandTotal` is still unverified.** It may not equal the "order revenue" the mock data uses (tax, shipping and promotions could be included or excluded). It must be confirmed before live revenue figures are shown.
10. `product.price.unitPrice` is assumed to be the per-unit price. Line totals aren't derived yet.
11. **An unknown `fulfillmentStatus` rejects the order.** It could hide a cancellation, so we don't guess revenue. A new Amazon status will therefore stop the sync until the mapping is updated, which is deliberate.
12. `salesChannel.marketplaceId` is optional. Orders without it are accepted, on the assumption that the request's `marketplaceIds` filter applied. An order from another marketplace is rejected.
13. **Decided (commit 3):** any non-USD amount rejects the record (US marketplace only); nothing is converted or assumed to be USD.
14. **Personal data:** `BUYER` and `RECIPIENT` are never requested (refused in the HTTP core) and have no models, so they're dropped at parse time. If such blocks ever appear, they're only counted (`personal_data_discarded`), never read or stored. A non-zero count should be investigated.

### FBA Inventory API v1 (`getInventorySummaries`, `details=true`)
15. Inbound stages are kept **separate**: `inboundWorkingQuantity` (shipment created, not yet shipped), `inboundShippedQuantity` (in transit) and `inboundReceivingQuantity` (being received). They aren't pre-summed. **Decided (commit 3):** the components are stored separately; shipped + receiving is kept only as a labelled *estimated inbound*, which is never added to fulfillable stock or days of cover.
16. A missing quantity means **unknown (`None`), not zero**.
17. A duplicate `sellerSku` on one page is rejected. If real responses can list the same SKU once per `condition`, that rule needs revisiting.
18. Only `total*` fields of the reserved, unfulfillable and researching breakdowns are mapped.

### General
19. Date-times must include a timezone; naive timestamps are rejected.
20. Money `amount` is documented as a decimal string. It's parsed exactly (as a `Decimal`), and numeric JSON is also accepted. `NaN` and infinity are rejected.
21. Unknown extra fields are ignored, so Amazon adding fields won't break parsing. Removing a required field will reject records, visibly.
