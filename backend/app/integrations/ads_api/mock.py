"""MOCK Amazon Advertising API client - deterministic fictional campaigns and metrics."""

from __future__ import annotations

import random
from datetime import UTC, date, datetime, timedelta

from app.integrations.base import CampaignDTO, CampaignMetricDTO
from app.integrations.mock_catalog import CAMPAIGNS

PAUSED_FOR_DAYS = 10  # paused mock campaigns show zero activity for the most recent N days


def _approx_binomial(rng: random.Random, n: int, p: float) -> int:
    mean = n * p
    return max(0, min(n, round(rng.gauss(mean, (mean * (1 - p)) ** 0.5))))


class MockAdvertisingApi:
    is_mock = True

    def __init__(self, seed: int, now: datetime | None = None):
        self.seed = seed
        self._fixed_now = now

    def _today(self) -> date:
        return (self._fixed_now or datetime.now(UTC)).date()

    def list_campaigns(self) -> list[CampaignDTO]:
        return [
            CampaignDTO(c.campaign_id, c.name, c.campaign_type, c.targeting_type, c.state,
                        c.daily_budget)
            for c in CAMPAIGNS
        ]

    def get_campaign_metrics(self, start: date, end: date) -> list[CampaignMetricDTO]:
        today = self._today()
        end = min(end, today - timedelta(days=1))  # ads reports lag; today is never complete
        out: list[CampaignMetricDTO] = []
        day = start
        while day <= end:
            for c in CAMPAIGNS:
                rng = random.Random(f"ads-{self.seed}-{c.campaign_id}-{day.isoformat()}")
                if c.state == "paused" and (today - day).days <= PAUSED_FOR_DAYS:
                    out.append(CampaignMetricDTO(c.campaign_id, day, 0, 0, 0.0, 0.0, 0))
                    continue
                impressions = max(0, round(rng.gauss(c.daily_budget * 140, c.daily_budget * 30)))
                clicks = _approx_binomial(rng, impressions, c.ctr)
                spend = round(min(clicks * c.cpc * rng.uniform(0.85, 1.15), c.daily_budget * 1.1), 2)
                orders = _approx_binomial(rng, clicks, c.cvr)
                sales = round(orders * c.aov * rng.uniform(0.9, 1.1), 2)
                out.append(CampaignMetricDTO(c.campaign_id, day, impressions, clicks, spend,
                                             sales, orders))
            day += timedelta(days=1)
        return out
