"""Sanity checks for upstream data.

An empty response is not proof that nothing exists: a wrong marketplace id, a revoked
permission, a suspended account or an API outage can all return zero records with HTTP 200.
Jobs call these checks right after fetching and BEFORE writing anything, so a suspicious
response never overwrites good data or auto-resolves alerts. The runner records such runs with
status "suspect" (never "succeeded") and raises an alert.
"""

from __future__ import annotations


class SuspectDataError(Exception):
    """Upstream data looks wrong. Nothing was saved."""


HINT = "Nothing was saved. Check the marketplace id, API permissions and account status."


def require_nonempty(what: str, received: int, *, known: int, live: bool) -> None:
    """Refuse an empty response when records are known to exist (or on any live first sync).

    `known` is how many matching records the local database already holds for the same scope.
    """
    if received > 0:
        return
    if known > 0:
        raise SuspectDataError(
            f"{what}: upstream returned 0 records, but {known} are already known locally. {HINT}")
    if live:
        raise SuspectDataError(
            f"{what}: upstream returned 0 records on the first live sync. {HINT}")
