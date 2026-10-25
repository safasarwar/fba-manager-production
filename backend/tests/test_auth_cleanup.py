"""Milestone 6: bounded, repeatable cleanup of expired sessions and stale login throttles."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, func, select

from app.auth.service import CLEANUP_GRACE, AuthService, LoginFailed
from app.models import LoginThrottle, UserSession
from tests.conftest import TEST_PASSWORD

T0 = datetime(2026, 10, 25, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now


@pytest.fixture
def auth(container):
    clock = Clock()
    svc = AuthService(container.session_factory, container.settings, clock=clock)
    svc.create_user("alice", TEST_PASSWORD, "viewer", actor="test")
    svc.clock = clock
    return svc


def add_session(svc, *, token="t", last_seen=None, expires=None, revoked=None):
    with svc.sf() as s:
        row = UserSession(token_hash=token, user_id=1, created_at=T0 - timedelta(days=30),
                          last_seen_at=last_seen or svc.clock(),
                          expires_at=expires or svc.clock() + timedelta(hours=8),
                          revoked_at=revoked)
        s.add(row)
        s.commit()
        return row.id


def add_throttle(svc, key, *, window_started, locked_until=None, failures=1):
    with svc.sf() as s:
        s.add(LoginThrottle(key=key, failures=failures, window_started_at=window_started,
                            locked_until=locked_until))
        s.commit()


def session_ids(svc):
    with svc.sf() as s:
        return set(s.scalars(select(UserSession.id)))


def throttle_keys(svc):
    with svc.sf() as s:
        return set(s.scalars(select(LoginThrottle.key)))


def test_sessions_are_removed_only_after_being_unusable_for_the_grace_period(auth):
    now, idle = auth.clock(), timedelta(minutes=auth.settings.session_idle_minutes)
    cutoff = now - CLEANUP_GRACE
    keep = {
        add_session(auth, token="active"),
        add_session(auth, token="revoked-recently", revoked=cutoff + timedelta(seconds=1)),
        add_session(auth, token="expired-recently", expires=cutoff + timedelta(seconds=1)),
        add_session(auth, token="idle-recently", last_seen=cutoff - idle + timedelta(seconds=1)),
    }
    gone = {
        add_session(auth, token="revoked-at-cutoff", revoked=cutoff),
        add_session(auth, token="expired-long-ago", expires=cutoff - timedelta(days=3)),
        add_session(auth, token="idle-long-ago", last_seen=cutoff - idle),
    }
    out = auth.cleanup()
    assert out == {"sessions_deleted": 3, "throttle_rows_deleted": 0, "more_remaining": False}
    assert session_ids(auth) == keep and not (gone & session_ids(auth))


def test_active_session_survives_and_still_authenticates(auth):
    token, _ = auth.login("alice", TEST_PASSWORD, ip="1.2.3.4", user_agent="t")
    auth.clock.now += CLEANUP_GRACE * 3   # a long time passes, but the user stays active ...
    with auth.sf() as s:                  # ... (their last request was just now)
        s.query(UserSession).update({UserSession.last_seen_at: auth.clock.now,
                                     UserSession.expires_at: auth.clock.now + timedelta(hours=1)})
        s.commit()
    auth.cleanup()
    assert auth.authenticate(token) is not None


def test_expired_session_is_unusable_before_and_after_cleanup(auth):
    token, _ = auth.login("alice", TEST_PASSWORD, ip="1.2.3.4", user_agent="t")
    auth.clock.now += timedelta(hours=9)  # past SESSION_MAX_HOURS
    assert auth.authenticate(token) is None
    auth.clock.now += CLEANUP_GRACE
    assert auth.cleanup()["sessions_deleted"] == 1
    assert auth.authenticate(token) is None


def test_throttles_needed_for_current_limits_are_kept(auth):
    now = auth.clock()
    window = timedelta(minutes=auth.settings.login_window_minutes)
    cutoff = now - CLEANUP_GRACE
    add_throttle(auth, "user:locked-now", window_started=now - timedelta(days=5),
                 locked_until=now + timedelta(minutes=10))
    add_throttle(auth, "ip:in-window", window_started=now - timedelta(minutes=1), failures=3)
    add_throttle(auth, "user:lock-ended-recently", window_started=now - timedelta(days=5),
                 locked_until=cutoff + timedelta(seconds=1))
    add_throttle(auth, "user:window-ended-recently", window_started=cutoff - window
                 + timedelta(seconds=1))
    add_throttle(auth, "user:stale", window_started=cutoff - window)
    add_throttle(auth, "ip:stale-old-lock", window_started=now - timedelta(days=9),
                 locked_until=now - timedelta(days=8))
    out = auth.cleanup()
    assert out["throttle_rows_deleted"] == 2
    assert throttle_keys(auth) == {"user:locked-now", "ip:in-window", "user:lock-ended-recently",
                                   "user:window-ended-recently"}


def test_cleanup_is_bounded_and_repeatable(auth):
    old = auth.clock() - CLEANUP_GRACE - timedelta(days=1)
    for i in range(5):
        add_session(auth, token=f"dead-{i}", revoked=old)
        add_throttle(auth, f"ip:10.0.0.{i}", window_started=old - timedelta(days=1))
    assert auth.cleanup(limit=2) == {"sessions_deleted": 2, "throttle_rows_deleted": 2,
                                     "more_remaining": True}
    assert auth.cleanup(limit=2)["more_remaining"] is True
    assert auth.cleanup(limit=2) == {"sessions_deleted": 1, "throttle_rows_deleted": 1,
                                     "more_remaining": False}
    assert auth.cleanup(limit=2) == {"sessions_deleted": 0, "throttle_rows_deleted": 0,
                                     "more_remaining": False}


def test_lockout_still_works_after_cleanup(auth):
    for _ in range(auth.settings.login_max_failures):
        with pytest.raises(LoginFailed):
            auth.login("alice", "wrong password!", ip="9.9.9.9", user_agent="t")
    auth.cleanup()
    from app.auth.service import LoginThrottled
    with pytest.raises(LoginThrottled):
        auth.login("alice", TEST_PASSWORD, ip="9.9.9.9", user_agent="t")


def test_failed_login_racing_with_cleanup_is_still_counted(auth, monkeypatch):
    """Cleanup deletes the throttle row right after a failed login READ it and before the login
    writes it (SQLite serialises the writes themselves): the login must still answer 401 and
    count the failure, not crash."""
    add_throttle(auth, "user:alice", window_started=auth.clock() - timedelta(days=5))
    real_record = AuthService._record_failure
    calls, fired = [], []

    def cleanup_commits_now(target, _context):
        # Only the read inside the first _record_failure (the lockout check reads it too).
        if target.key == "user:alice" and len(calls) == 1 and not fired:
            fired.append(1)
            with auth.sf() as other:
                other.query(LoginThrottle).filter_by(key="user:alice").delete()
                other.commit()

    def counting(self, s, keys, now):
        calls.append(1)
        return real_record(self, s, keys, now)

    monkeypatch.setattr(AuthService, "_record_failure", counting)
    event.listen(LoginThrottle, "load", cleanup_commits_now)
    try:
        with pytest.raises(LoginFailed):
            auth.login("alice", "wrong password!", ip="5.5.5.5", user_agent="t")
    finally:
        event.remove(LoginThrottle, "load", cleanup_commits_now)
    assert fired and len(calls) == 2               # the first write hit the vanished row
    with auth.sf() as s:
        assert s.get(LoginThrottle, "user:alice").failures == 1
        assert s.get(LoginThrottle, "ip:5.5.5.5").failures == 1


def test_cleanup_job_runs_through_the_job_runner(container):
    r = container.runner.run("cleanup_auth")
    assert r.status == "succeeded"
    assert r.result == {"sessions_deleted": 0, "throttle_rows_deleted": 0,
                        "more_remaining": False}
    assert not container.runner.registry["cleanup_auth"].mutates_account
    with container.session_factory() as s:
        assert s.scalar(select(func.count()).select_from(UserSession)) == 0
