"""MOCK DATA ONLY - a fictional catalog used by the mock SP-API / Ads API clients.

Nothing here represents the client's real products, ASINs, prices or performance.
SKUs, ASINs and order ids are all prefixed with MOCK so they cannot be mistaken for live data.
"""

from __future__ import annotations

from dataclasses import dataclass

MOCK_BRAND = "[MOCK] DemoBrand"


@dataclass(frozen=True)
class MockParent:
    sku: str
    title: str
    variation_theme: str | None  # None => standalone listing (no variations)


@dataclass(frozen=True)
class MockChild:
    sku: str
    parent_sku: str | None
    size: str | None
    price: float
    min_price: float
    max_price: float
    unit_cost: float
    fba_fee: float
    daily_velocity: float  # average units/day, drives mock order generation
    fulfillable: int
    inbound: int
    status: str = "active"
    listing_issues: int = 0


PARENTS: list[MockParent] = [
    MockParent("MOCK-YOGA", "[MOCK] Bamboo Yoga Mat, Non-Slip, 6mm", "Size"),
    MockParent("MOCK-SOCK", "[MOCK] Merino Wool Running Socks, Cushioned", "Size"),
    MockParent("MOCK-BOTL", "[MOCK] Insulated Stainless Steel Water Bottle", "Size"),
    MockParent("MOCK-TEE", "[MOCK] Organic Cotton Crew T-Shirt", "Size"),
    MockParent("MOCK-BAGS", "[MOCK] Reusable Silicone Food Storage Bags, 6-Pack", None),
]

CHILDREN: list[MockChild] = [
    # sku, parent, size, price, min, max, cost, fba fee, velocity, fulfillable, inbound
    MockChild("MOCK-YOGA-S", "MOCK-YOGA", "Small", 34.99, 29.99, 42.99, 9.80, 6.10, 3.0, 40, 0),
    MockChild("MOCK-YOGA-M", "MOCK-YOGA", "Medium", 39.99, 33.99, 47.99, 11.20, 6.85, 5.0, 420, 0),
    MockChild("MOCK-YOGA-L", "MOCK-YOGA", "Large", 44.99, 38.99, 52.99, 12.90, 7.40, 2.0, 70, 0),
    MockChild("MOCK-SOCK-S", "MOCK-SOCK", "Small", 18.99, 15.99, 22.99, 4.10, 3.86, 1.5, 300, 0),
    MockChild("MOCK-SOCK-M", "MOCK-SOCK", "Medium", 18.99, 15.99, 22.99, 4.10, 3.86, 4.0, 260, 200),
    MockChild("MOCK-SOCK-L", "MOCK-SOCK", "Large", 19.99, 16.99, 23.99, 4.30, 3.86, 3.5, 150, 0),
    MockChild("MOCK-SOCK-XL", "MOCK-SOCK", "X-Large", 19.99, 16.99, 23.99, 4.30, 3.86, 1.0, 90, 0),
    MockChild("MOCK-BOTL-12", "MOCK-BOTL", "12 oz", 22.99, 19.99, 27.99, 5.20, 4.75, 2.0, 200, 0),
    MockChild("MOCK-BOTL-20", "MOCK-BOTL", "20 oz", 26.99, 22.99, 31.99, 6.10, 5.40, 6.0, 0, 300),
    MockChild("MOCK-BOTL-32", "MOCK-BOTL", "32 oz", 31.99, 26.99, 37.99, 7.30, 6.20, 4.0, 330, 0),
    MockChild("MOCK-BOTL-40", "MOCK-BOTL", "40 oz", 35.99, 30.99, 41.99, 8.10, 6.95, 1.2, 60, 0),
    MockChild("MOCK-TEE-S", "MOCK-TEE", "Small", 24.99, 19.99, 29.99, 6.40, 4.10, 2.5, 180, 0),
    MockChild("MOCK-TEE-M", "MOCK-TEE", "Medium", 24.99, 19.99, 29.99, 6.40, 4.10, 5.0, 250, 0),
    MockChild("MOCK-TEE-L", "MOCK-TEE", "Large", 24.99, 19.99, 29.99, 6.60, 4.10, 4.5, 120, 0),
    MockChild("MOCK-TEE-XL", "MOCK-TEE", "X-Large", 26.99, 21.99, 31.99, 6.90, 4.32, 3.0, 240, 0),
    MockChild("MOCK-TEE-XXL", "MOCK-TEE", "XX-Large", 26.99, 21.99, 31.99, 7.10, 4.32, 1.0, 220, 0,
              status="suppressed", listing_issues=2),
    MockChild("MOCK-BAGS-6PK", None, None, 21.99, 17.99, 26.99, 4.90, 4.40, 7.0, 600, 0),
]

REFERRAL_FEE_PCT = 15.0

US_STATES = ["CA", "TX", "FL", "NY", "WA", "IL", "PA", "OH", "GA", "NC", "AZ", "CO", "MA", "NJ"]


@dataclass(frozen=True)
class MockCampaign:
    campaign_id: str
    name: str
    campaign_type: str
    targeting_type: str
    state: str
    daily_budget: float
    cpc: float
    ctr: float
    cvr: float
    aov: float


CAMPAIGNS: list[MockCampaign] = [
    MockCampaign("MOCK-CMP-001", "[MOCK] SP Auto - Yoga Mat", "SP", "auto", "enabled",
                 25.0, 0.92, 0.0045, 0.11, 39.5),
    MockCampaign("MOCK-CMP-002", "[MOCK] SP Exact - Yoga Mat", "SP", "manual", "enabled",
                 40.0, 1.35, 0.0080, 0.14, 40.2),
    MockCampaign("MOCK-CMP-003", "[MOCK] SP Auto - Running Socks", "SP", "auto", "enabled",
                 15.0, 0.71, 0.0038, 0.07, 19.4),
    MockCampaign("MOCK-CMP-004", "[MOCK] SP Exact - Water Bottle", "SP", "manual", "enabled",
                 50.0, 1.10, 0.0072, 0.12, 29.8),
    MockCampaign("MOCK-CMP-005", "[MOCK] SB Brand - All Products", "SB", "manual", "enabled",
                 30.0, 1.60, 0.0031, 0.09, 34.0),
    MockCampaign("MOCK-CMP-006", "[MOCK] SP Auto - T-Shirt", "SP", "auto", "paused",
                 20.0, 0.84, 0.0041, 0.08, 25.6),
]
