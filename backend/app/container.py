"""Wires settings, database, integrations, notifier and job runner together."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import sessionmaker

from app.auth.service import AuthService
from app.config import Settings
from app.db import init_db, make_engine, make_session_factory
from app.integrations.factory import ClientFactory
from app.jobs.definitions import JOBS, SEED_ORDER
from app.jobs.runner import JobRunner, JobRunResult
from app.models import Product
from app.notifications import Notifier


@dataclass
class Container:
    settings: Settings
    engine: Engine
    session_factory: sessionmaker
    clients: ClientFactory
    notifier: Notifier
    runner: JobRunner
    auth: AuthService

    def is_empty(self) -> bool:
        with self.session_factory() as s:
            return s.scalar(select(func.count()).select_from(Product)) == 0

    def seed_mock_data(self, trigger: str = "seed") -> list[JobRunResult]:
        """Populate the MOCK database by running every sync job against the mock clients."""
        if not self.settings.is_mock:
            raise RuntimeError("Refusing to seed: seeding is only allowed in APP_MODE=mock")
        return [self.runner.run(name, trigger=trigger) for name in SEED_ORDER]


def build_container(settings: Settings, sleep: Callable[[float], None] = time.sleep) -> Container:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    engine = make_engine(settings.resolved_database_url)
    init_db(engine, settings.data_source, backup_dir=settings.resolved_backup_dir)
    sf = make_session_factory(engine)
    clients = ClientFactory(settings, sf)
    notifier = Notifier(settings)
    runner = JobRunner(sf, settings, clients, notifier, JOBS, sleep=sleep)
    return Container(settings, engine, sf, clients, notifier, runner, AuthService(sf, settings))
