"""Outcomes for resumable syncs."""

from __future__ import annotations


class SyncPaused(Exception):
    """The sync saved some progress and stopped early on purpose (rate-limit budget or page cap).

    Everything saved so far is committed together with its checkpoint, so the next run resumes
    exactly where this one stopped. Recorded as job status "partial" - never "succeeded", because
    the data set is not complete yet.
    """

    def __init__(self, reason: str, result: dict):
        super().__init__(reason)
        self.result = result
