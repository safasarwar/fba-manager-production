from datetime import UTC, datetime, timedelta

import pytest

from app.integrations.ads_api.mock import MockAdvertisingApi
from app.integrations.base import IntegrationNotConfigured, LiveIntegrationNotImplemented
from app.integrations.factory import ClientFactory
from app.integrations.sp_api.mock import MockSellingPartnerApi
from app.safety import MutationBlocked
from tests.conftest import FAKE_SP_CREDS, make_settings

NOW = datetime(2026, 10, 19, 12, 0, tzinfo=UTC)


def test_mock_orders_are_deterministic_and_labelled(tmp_path):
    a = MockSellingPartnerApi(42, tmp_path / "s.json", now=NOW)
    b = MockSellingPartnerApi(42, tmp_path / "s.json", now=NOW)
    since = NOW - timedelta(days=5)
    oa, ob = a.list_orders(since, NOW), b.list_orders(since, NOW)
    assert oa and [o.amazon_order_id for o in oa] == [o.amazon_order_id for o in ob]
    assert all(o.amazon_order_id.startswith("MOCK-") for o in oa)
    assert all(o.purchase_date <= NOW for o in oa)
    assert len({o.amazon_order_id for o in oa}) == len(oa)


def test_mock_catalog_has_size_variations(tmp_path):
    items = MockSellingPartnerApi(42, tmp_path / "s.json").list_catalog()
    assert all(i.sku.startswith("MOCK-") and i.asin.startswith("MOCK") for i in items)
    yoga = [i for i in items if i.parent_sku == "MOCK-YOGA"]
    assert {i.size for i in yoga} == {"Small", "Medium", "Large"}
    assert any(i.parent_sku is None and not i.is_parent for i in items)  # standalone listing


def test_mock_price_update_persists_in_mock_state(tmp_path):
    api = MockSellingPartnerApi(42, tmp_path / "s.json")
    r = api.update_price("MOCK-YOGA-M", 41.49)
    assert r.kind == "confirmed" and r.is_mock and "MOCK" in r.message
    again = MockSellingPartnerApi(42, tmp_path / "s.json")
    assert next(i for i in again.list_catalog() if i.sku == "MOCK-YOGA-M").price == 41.49


def test_mock_ads_never_report_today(tmp_path):
    api = MockAdvertisingApi(42, now=NOW)
    rows = api.get_campaign_metrics(NOW.date() - timedelta(days=3), NOW.date())
    assert rows and max(r.date for r in rows) == NOW.date() - timedelta(days=1)


def test_live_mode_without_credentials_fails_clearly(tmp_path):
    f = ClientFactory(make_settings(tmp_path, app_mode="live"))
    with pytest.raises(IntegrationNotConfigured, match="SP_API_REFRESH_TOKEN"):
        f.sp_api()
    with pytest.raises(IntegrationNotConfigured, match="ADS_API_PROFILE_ID"):
        f.ads_api()


def test_live_clients_never_return_data(tmp_path):
    api = ClientFactory(make_settings(tmp_path, app_mode="live", **FAKE_SP_CREDS)).sp_api()
    assert api.is_mock is False
    for call in (api.list_catalog, api.get_inventory, api.get_account_health,
                 lambda: api.list_orders(NOW, NOW)):
        with pytest.raises(LiveIntegrationNotImplemented, match="No data was fetched"):
            call()
    with pytest.raises(MutationBlocked):  # a write is refused before it reaches the client
        api.update_price("X", 1.0)
