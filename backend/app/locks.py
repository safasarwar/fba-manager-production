"""Expiring named locks in the `job_locks` table (job runs and per-SKU price changes).

* acquire: inserts the row; the primary key makes a second holder impossible. An EXPIRED row is
  deleted first, so a crashed holder cannot block the name forever.
* renew / release / verify_held: only the owner token that acquired the lock can do these.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import delete, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.models import JobLock


class LockLostError(RuntimeError):
    """This holder no longer owns its lock (it expired and was taken over, or was recovered).
    Work done under it must not be saved."""


def acquire(sf: sessionmaker, name: str, owner: str, now: datetime, ttl_seconds: float) -> bool:
    with sf() as s:
        s.execute(delete(JobLock).where(JobLock.job_name == name, JobLock.expires_at <= now))
        s.add(JobLock(job_name=name, owner=owner, acquired_at=now,
                      expires_at=now + timedelta(seconds=ttl_seconds)))
        try:
            s.commit()
            return True
        except IntegrityError:
            s.rollback()
            return False


def renew(sf: sessionmaker, name: str, owner: str, now: datetime, ttl_seconds: float) -> bool:
    """Extend the lock. False if this owner no longer holds it (nothing is changed then)."""
    with sf() as s:
        n = s.execute(update(JobLock).where(JobLock.job_name == name, JobLock.owner == owner)
                      .values(expires_at=now + timedelta(seconds=ttl_seconds))
                      .execution_options(synchronize_session=False)).rowcount
        s.commit()
        return n == 1


def release(sf: sessionmaker, name: str, owner: str) -> None:
    with sf() as s:
        s.execute(delete(JobLock).where(JobLock.job_name == name, JobLock.owner == owner))
        s.commit()


def fence(session: Session, name: str, owner: str, now: datetime, ttl_seconds: float) -> None:
    """Inside the caller's transaction: prove this holder still owns the lock AND that it has
    not expired, and extend it. Raise LockLostError otherwise - even if nobody took it over: an
    expired lease may already have been treated as abandoned (recovery), so its holder must not
    continue. Like verify_held, the UPDATE takes SQLite's write lock until the caller commits."""
    n = session.execute(update(JobLock).where(JobLock.job_name == name, JobLock.owner == owner,
                                              JobLock.expires_at > now)
                        .values(expires_at=now + timedelta(seconds=ttl_seconds))
                        .execution_options(synchronize_session=False)).rowcount
    if n != 1:
        raise LockLostError(f"Lock '{name}' is no longer held by this holder (expired, taken "
                            "over or released)")


def verify_held(session: Session, name: str, owner: str, now: datetime) -> None:
    """Inside the caller's transaction: raise LockLostError unless the lock is still held and
    unexpired. The UPDATE also takes SQLite's write lock, so nobody can take the lock over between
    this check and the caller's commit."""
    n = session.execute(update(JobLock).where(JobLock.job_name == name, JobLock.owner == owner,
                                              JobLock.expires_at > now)
                        .values(owner=owner).execution_options(synchronize_session=False)).rowcount
    if n != 1:
        raise LockLostError(f"Lock '{name}' is no longer held by this run (expired and taken "
                            "over, or recovered as abandoned); nothing from it was saved")
