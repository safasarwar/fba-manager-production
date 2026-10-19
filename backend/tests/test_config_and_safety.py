import json

import pytest
from pydantic import ValidationError

from app.config import LIVE_MUTATIONS_ACK_PHRASE, AppMode
from app.db import DataModeMismatchError, init_db, make_engine
from app.safety import MutationBlocked, check_mutation_allowed
from tests.conftest import ARMED, make_settings


def test_defaults_are_mock_and_disarmed(tmp_path):
    s = make_settings(tmp_path)
    assert s.app_mode is AppMode.MOCK
    assert s.live_mutations_armed is False
    assert s.resolved_database_url.endswith("fba_mock.db")


def test_modes_use_separate_databases(tmp_path):
    assert make_settings(tmp_path, app_mode="live").resolved_database_url.endswith("fba_live.db")


def test_live_mode_refuses_mock_database(tmp_path):
    with pytest.raises(ValidationError):
        make_settings(tmp_path, app_mode="live", database_url="sqlite:///x/fba_mock.db")


def test_unknown_mutation_scope_rejected(tmp_path):
    with pytest.raises(ValidationError):
        make_settings(tmp_path, live_mutation_scopes="pricing,everything")


def test_public_summary_never_contains_secrets(tmp_path):
    s = make_settings(tmp_path, sp_api_lwa_client_secret="SUPERSECRET-1",
                      sp_api_refresh_token="SUPERSECRET-2", sp_api_lwa_client_id="id",
                      notify_webhook_url="https://hooks.example/SUPERSECRET-3")
    dumped = json.dumps(s.public_summary())
    assert "SUPERSECRET" not in dumped
    assert s.public_summary()["sp_api_configured"] is True


def test_db_refuses_other_mode(tmp_path):
    engine = make_engine(f"sqlite:///{(tmp_path / 'x.db').as_posix()}")
    init_db(engine, "mock")
    with pytest.raises(DataModeMismatchError):
        init_db(engine, "live")
    engine.dispose()


def test_mock_mode_allows_mutations(tmp_path):
    check_mutation_allowed(make_settings(tmp_path), "pricing")


@pytest.mark.parametrize("overrides, reason", [
    ({}, "LIVE_MUTATIONS_ENABLED"),
    ({"live_mutations_enabled": True}, "LIVE_MUTATIONS_ACK"),
    ({"live_mutations_enabled": True, "live_mutations_ack": "yes"}, "LIVE_MUTATIONS_ACK"),
    ({"live_mutations_enabled": True, "live_mutations_ack": LIVE_MUTATIONS_ACK_PHRASE,
      "live_mutation_scopes": "ppc"}, "LIVE_MUTATION_SCOPES"),
])
def test_live_mutations_need_all_three_switches(tmp_path, overrides, reason):
    s = make_settings(tmp_path, app_mode="live", **overrides)
    with pytest.raises(MutationBlocked, match=reason):
        check_mutation_allowed(s, "pricing")


def test_live_mutation_allowed_when_fully_armed(tmp_path):
    s = make_settings(tmp_path, app_mode="live", **ARMED)
    assert s.live_mutations_armed
    check_mutation_allowed(s, "pricing")
    with pytest.raises(MutationBlocked):
        check_mutation_allowed(s, "ppc")  # still scoped


def test_unknown_scope_is_programming_error(tmp_path):
    with pytest.raises(ValueError):
        check_mutation_allowed(make_settings(tmp_path), "delete_account")
