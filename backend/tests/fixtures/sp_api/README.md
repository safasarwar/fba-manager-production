# Synthetic SP-API fixtures

Every file here is **synthetic**. They were hand-written from Amazon's published response schemas (developer-docs.amazon, checked October 2026) for:

* Listings Items API v2021-08-01, `searchListingsItems`
* Orders API v2026-01-01, `searchOrders`
* FBA Inventory API v1, `getInventorySummaries`

They are **not** captured from Amazon and are **not proof** that real responses match.

* SKUs start with `SYN-`, ASINs with `B0SYNTH` and order IDs with `999-`.
* The personal-data blocks in `orders_with_personal_data.json` use obviously fake values. They exist only to prove the code discards them.
